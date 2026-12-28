"""Tests for REC-213: Context <-> Agent Connect Hub UI (Today Topology Strip, Unified #agents Hub) & Native Menu Bar."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from context_eval.workbench import _render_workbench_html

_REPO_ROOT = Path(__file__).resolve().parents[1]
_ASSETS_DIR = _REPO_ROOT / "packages" / "eval" / "src" / "context_eval" / "workbench_assets"
_CSS_PATH = _ASSETS_DIR / "workbench.css"
_TODAY_JS = _ASSETS_DIR / "today.js"
_AGENTS_JS = _ASSETS_DIR / "agents_plugins.js"
_ENGINE_SWIFT = _REPO_ROOT / "native" / "RawMemoryApp" / "Sources" / "RawMemoryApp" / "EngineManager.swift"
_MENUBAR_SWIFT = _REPO_ROOT / "native" / "RawMemoryApp" / "Sources" / "RawMemoryApp" / "MenuBarView.swift"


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


def _run_jsdom_script(tmp_path: Path, name: str, script: str) -> dict:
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


def test_connect_hub_static_css_js_and_swift_guards() -> None:
    node_bin = shutil.which("node")
    assert node_bin, "node binary required for JS syntax checks"
    for js_file in sorted(_ASSETS_DIR.glob("*.js")):
        chk = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True, timeout=10.0)
        assert chk.returncode == 0, f"Syntax error in {js_file.name}: {chk.stderr}"

    inline_re = re.compile(r"\bon(?:click|change|input|keydown|dblclick)\s*=", re.IGNORECASE)
    assert not inline_re.search(_TODAY_JS.read_text(encoding="utf-8")), "today.js must have zero inline on* handlers"
    assert not inline_re.search(_AGENTS_JS.read_text(encoding="utf-8")), "agents_plugins.js must have zero inline on* handlers"

    css = _CSS_PATH.read_text(encoding="utf-8")
    assert css.count("{") == css.count("}"), "Unbalanced CSS braces in workbench.css"
    marker = "Context <-> Agent Connect Hub & Today Topology Strip (REC-213)"
    assert marker in css, "Missing .chub-* CSS section in workbench.css"
    chub_css = css.split(marker, 1)[1]
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", chub_css), "New .chub-* CSS must contain ZERO hardcoded hex colors"
    assert ".chub-strip" in chub_css and ".chub-cloud-grid" in chub_css and ".chub-privacy-banner" in chub_css

    eng_swift = _ENGINE_SWIFT.read_text(encoding="utf-8")
    for tok in (
        "connectedNames",
        "remoteEnabled",
        "remoteActiveGrants",
        "remotePublicUrl",
        '"connected_names"',
        '"remote_enabled"',
        '"remote_active_grants"',
        '"remote_public_url"',
    ):
        assert tok in eng_swift, f"EngineManager.swift missing {tok}"

    mb_swift = _MENUBAR_SWIFT.read_text(encoding="utf-8")
    assert "本机已连" in mb_swift
    assert "云端在线" in mb_swift
    assert 'openWorkbench(route: "agents")' in mb_swift


def test_today_context_agent_topology_strip_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const data = JSON.parse(fs.readFileSync(process.argv[1], 'utf-8'));

const dom = new JSDOM(data.html, {
  url: 'http://127.0.0.1:8765/#today',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.__errs = [];
    win.localStorage.setItem('rawmemory_quickstart_dismissed_v1', '1');
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.navigator.clipboard = { writeText: async () => {} };
    win.fetch = async (url) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/v1/connect/overview')) {
        return ok({
          ok: true,
          sources: {
            active_count: 4,
            total_events: 4200,
            items: [
              { id: 'browser', label: '浏览器', active: true, count: 3000 },
              { id: 'ai_chat', label: 'AI 对话', active: true, count: 1100 },
              { id: 'knowledge', label: '知识库', active: true, count: 100 },
              { id: 'vault_t1', label: '加密资料 T1', active: true, count: 5 },
            ],
          },
          local: {
            connected_count: 2,
            detected_count: 4,
            total_count: 9,
            connected_names: ['Antigravity', 'Claude Code'],
            clients: [],
          },
          remote: {
            running: true,
            port: 8766,
            tunnel_mode: 'cloudflared',
            public_url: 'https://demo.trycloudflare.com',
            mcp_endpoint_url: 'https://demo.trycloudflare.com/mcp',
            cloudflared_available: true,
            tailscale_available: false,
            active_grants_count: 1,
            grants: [],
            recent_audit: [],
          },
          cloud_presets: [
            {
              id: 'grok',
              name: 'Grok / Grok Bot',
              vendor: 'xAI',
              protocol: 'remote_mcp',
              setup_url: 'https://grok.com/connectors',
              steps: ['打开 `grok.com/connectors` 新增连接器', '粘贴 `/mcp` 地址与专属 Token'],
            },
          ],
        });
      }
      if (u.startsWith('/api/v1/today/pulse')) return ok({ recall: {}, rhythm: { active_sources_count: 3, days: [] }, echoes: [], recent_memories: [] });
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: {} });
      if (u.startsWith('/api/agents/status')) return ok({ clients: [], connected_count: 2, installed_count: 4 });
      if (u.startsWith('/api/channels/status')) return ok({ channels: [], im_sessions: [], doctors: {} });
      if (u.startsWith('/api/plugins')) return ok({ plugins: [] });
      if (u.startsWith('/api/vault/status')) return ok({ initialized: false, unlocked: false, pending_requests: [] });
      if (u.startsWith('/api/v2/md-memory/index')) return { ok: true, status: 200, json: async () => ({ enabled: false }) };
      if (u.startsWith('/api/memory/atlas')) return ok({ memories: [], decisions: [], summary: {}, user_profile: {}, project_profiles: {} });
      if (u.startsWith('/api/debug/overview')) return ok({ projects: [] });
      if (u.startsWith('/api/v1/feed/memory-diffs')) return ok({ batches: [] });
      if (u.startsWith('/api/v1/dream/config')) return ok({ config: { enabled: true }, scheduler: {}, runners: {} });
      if (u.startsWith('/api/v1/dream/runs')) return ok({ runs: [] });
      return ok({});
    };
  },
});

async function run() {
  const w = dom.window;
  const doc = w.document;
  await new Promise((r) => setTimeout(r, 260));
  const tab = doc.getElementById('tab-today');
  const statusCard = tab.querySelector('.hb-rail-card[data-rail-card="status"]');
  const cardText = statusCard ? statusCard.textContent : '';
  const filledLabels = Array.from(tab.querySelectorAll('.md-btn--filled')).map((b) => b.textContent.trim());
  const srcPills = Array.from(statusCard ? statusCard.querySelectorAll('[data-home-action="open-plugins"]') : []).map((b) => b.textContent.trim());
  const agentChips = Array.from(statusCard ? statusCard.querySelectorAll('[data-home-action="chub-open-agents"]:not(.hb-connect-cta)') : []).map((b) => b.textContent.trim());
  const ctaText = statusCard?.querySelector('.hb-connect-cta')?.textContent?.trim() || '';

  // Jump to #plugins via active source pill
  statusCard?.querySelector('[data-home-action="open-plugins"]')?.click();
  const tabAfterSources = w.eval('STATE.tab');

  // Jump to #agents remote tab via cloud chip
  w.switchTab('today');
  await new Promise((r) => setTimeout(r, 40));
  tab.querySelector('.hb-pill-cloud')?.click();
  const tabAfterCloud = w.eval('STATE.tab');
  const chubTabAfterCloud = w.eval('CONNECT_HUB_STATE.tab');

  // Jump to #agents local tab via '+ 连接 Agent' button
  w.switchTab('today');
  await new Promise((r) => setTimeout(r, 40));
  tab.querySelector('.hb-connect-cta')?.click();
  const tabAfterCta = w.eval('STATE.tab');
  const chubTabAfterCta = w.eval('CONNECT_HUB_STATE.tab');

  console.log(JSON.stringify({
    errs: w.__errs,
    hasStatusCard: Boolean(statusCard),
    hasSourcesHeading: cardText.includes('活跃来源 (4)'),
    hasAgentsHeading: cardText.includes('已连接 Agent'),
    filledLabels,
    srcPills,
    agentChips,
    ctaText,
    tabAfterSources,
    tabAfterCloud,
    chubTabAfterCloud,
    tabAfterCta,
    chubTabAfterCta,
  }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom_script(tmp_path, "today_connect_strip", script)
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"
    assert out["hasStatusCard"] is True
    assert out["hasSourcesHeading"] is True
    assert out["hasAgentsHeading"] is True
    assert out["filledLabels"] == []
    assert out["srcPills"] == ["浏览器", "AI 对话", "知识库", "+1"]
    assert out["agentChips"] == ["Antigravity", "Claude Code", "云端: 1"]
    assert out["ctaText"] == "+ 连接 Agent"
    assert out["tabAfterSources"] == "plugins"
    assert out["tabAfterCloud"] == "agents" and out["chubTabAfterCloud"] == "remote"
    assert out["tabAfterCta"] == "agents" and out["chubTabAfterCta"] == "local"


def test_agents_unified_connect_hub_all_tabs_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const data = JSON.parse(fs.readFileSync(process.argv[1], 'utf-8'));

const dom = new JSDOM(data.html, {
  url: 'http://127.0.0.1:8765/#agents',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.__errs = [];
    win.__xssTriggered = false;
    win.__copied = [];
    win.__calls = [];
    win.__remoteRunning = false;
    win.__grants = [
      {
        id: 'gr_existing',
        label: 'Existing Bot <img src=x onerror="window.__xssTriggered=true">',
        client_preset: 'claude_ai',
        scopes: ['memories:read', 'knowledge:read'],
        created_at_ms: Date.now() - 3600000,
        last_used_ms: Date.now() - 60000,
        revoked: false,
      },
    ];
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.navigator.clipboard = { writeText: async (v) => { win.__copied.push(String(v)); } };

    const nineClients = [
      { id: 'antigravity', name: 'Antigravity', vendor: 'Google', desc: 'Agent IDE', installed: true, detected: true, connected: true, needs_upgrade: false, up_to_date: true, scope_summary: '记忆 + 知识库 + Vault T1', restart_hint: '重启生效' },
      { id: 'claude_code', name: 'Claude Code', vendor: 'Anthropic', desc: 'CLI Agent', installed: true, detected: true, connected: true, needs_upgrade: true, up_to_date: false, scope_summary: '记忆 + 知识库 + Vault T1', restart_hint: '重启生效' },
      { id: 'codex', name: 'Codex', vendor: 'OpenAI', desc: 'CLI Agent', installed: true, detected: true, connected: false, needs_upgrade: false, scope_summary: '记忆 + 知识库 + Vault T1', restart_hint: '重启生效' },
      { id: 'cursor', name: 'Cursor', vendor: 'Anysphere', desc: 'AI IDE', installed: false, detected: false, connected: false, scope_summary: '记忆 + 知识库 + Vault T1', restart_hint: '重启生效' },
      { id: 'windsurf', name: 'Windsurf', vendor: 'Codeium', desc: 'AI IDE', installed: false, detected: false, connected: false, scope_summary: '记忆 + 知识库 + Vault T1', restart_hint: '重启生效' },
      { id: 'claude_desktop', name: 'Claude Desktop', vendor: 'Anthropic', desc: 'Desktop App', installed: false, detected: false, connected: false, scope_summary: '记忆 + 知识库 + Vault T1', restart_hint: '重启生效' },
      { id: 'gemini_cli', name: 'Gemini CLI', vendor: 'Google', desc: 'Terminal Agent', installed: true, detected: true, connected: false, scope_summary: '记忆 + 知识库 + Vault T1', restart_hint: '重启生效' },
      { id: 'opencode', name: 'OpenCode', vendor: 'SST', desc: 'Open-source Terminal Agent', installed: true, detected: true, connected: false, scope_summary: '记忆 + 知识库 + Vault T1', restart_hint: '重启生效' },
      { id: 'zed', name: 'Zed', vendor: 'Zed Industries', desc: 'High-speed Editor', installed: false, detected: false, connected: false, scope_summary: '记忆 + 知识库 + Vault T1', restart_hint: '重启生效' },
    ];

    win.fetch = async (url, init = {}) => {
      const u = String(url);
      const method = String(init.method || 'GET').toUpperCase();
      const body = init.body ? JSON.parse(String(init.body)) : null;
      if (method !== 'GET') win.__calls.push({ method, url: u, body });
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });

      if (u.startsWith('/api/v1/connect/local/install-all')) {
        return ok({ ok: true, installed_count: 3, installed_ids: ['codex', 'gemini_cli', 'opencode'], skipped_ids: ['antigravity'], errors: [] });
      }
      if (u.startsWith('/api/v1/connect/remote/start')) {
        win.__remoteRunning = true;
        return ok({
          ok: true,
          status: {
            running: true,
            port: 8766,
            tunnel_mode: body?.tunnel_mode || 'cloudflared',
            public_url: 'https://live-demo.trycloudflare.com',
            mcp_endpoint_url: 'https://live-demo.trycloudflare.com/mcp',
          },
        });
      }
      if (u.startsWith('/api/v1/connect/remote/stop')) {
        win.__remoteRunning = false;
        return ok({ ok: true, status: { running: false, port: 8766, public_url: '', mcp_endpoint_url: '' } });
      }
      if (u.startsWith('/api/v1/connect/remote/token')) {
        const g = {
          id: 'gr_grok_1',
          label: body?.label || 'Grok / Grok Bot',
          client_preset: body?.client_preset || 'grok',
          scopes: body?.scopes || ['memories:read', 'knowledge:read'],
          created_at_ms: Date.now(),
          last_used_ms: null,
          revoked: false,
        };
        win.__grants.unshift(g);
        return ok({
          ok: true,
          token: 'rm_cloud_secret_once_xyz123',
          grant: g,
          mcp_endpoint_url: 'https://live-demo.trycloudflare.com/mcp',
        });
      }
      if (u.startsWith('/api/v1/connect/remote/grants/') && method === 'DELETE') {
        const gid = decodeURIComponent(u.split('/').pop());
        win.__grants = win.__grants.map((g) => (g.id === gid ? { ...g, revoked: true } : g));
        return ok({ ok: true, revoked_id: gid });
      }
      if (u.startsWith('/api/v1/connect/brief/export')) {
        if (win.__delayBrief) await new Promise(resolve => {win.__finishBrief = resolve;});
        return ok({
          ok: true, project: body.project,
          markdown: win.__overrideBrief || '# Portable Context Brief\n- Prefer concise summaries',
          approx_tokens: 1420,
          stats: { memories: 12, decisions: 3, knowledge: 4 },
          scrubbed: true,
        });
      }
      if (u.startsWith('/api/v1/connect/overview')) {
        return ok({
          ok: true,
          sources: { active_count: 4, total_events: 1200, items: [] },
          local: {
            connected_count: 2,
            detected_count: 5,
            total_count: 9,
            connected_names: ['Antigravity', 'Claude Code'],
            clients: nineClients,
          },
          remote: {
            running: win.__remoteRunning,
            port: 8766,
            tunnel_mode: 'cloudflared',
            public_url: win.__remoteRunning ? 'https://live-demo.trycloudflare.com' : '',
            mcp_endpoint_url: win.__remoteRunning ? 'https://live-demo.trycloudflare.com/mcp' : '',
            cloudflared_available: true,
            tailscale_available: false,
            active_grants_count: win.__grants.filter((g) => !g.revoked).length,
            grants: win.__grants,
            recent_audit: [
              { ts_ms: Date.now() - 12000, agent_label: 'Claude.ai', tool: 'recall_memory', status: 'ok', latency_ms: 42 },
            ],
          },
          cloud_presets: [
            {
              id: 'grok',
              name: 'Grok / Grok Bot',
              vendor: 'xAI',
              protocol: 'remote_mcp',
              setup_url: 'https://grok.com/connectors',
              steps: ['打开 `grok.com/connectors` 新增连接器', '粘贴 `/mcp` 地址与专属 Token'],
            },
          ],
        });
      }
      if (u.startsWith('/api/agents/status')) {
        return ok({
          connected_count: 2,
          installed_count: 5,
          visibility: { decisions_shareable: 5, memories_shareable: 20, raw_shareable: 300, raw_local_only: 40 },
          dream_status: { due: false, memory_index_lines: 60, memory_index_max_lines: 200, new_pending_episodes: 0 },
          clients: nineClients,
          tools: [{ name: 'recall_memory', group: 'read', desc: '召回记忆' }],
          universal_json: '{"mcpServers":{}}',
          codex_toml: '[mcp]',
        });
      }
      if (u.startsWith('/api/debug/overview')) return ok({ projects: [{ project: 'alpha-core', event_count: 80 }] });
      if (u.startsWith('/api/v2/md-memory/index')) return { ok: true, status: 200, json: async () => ({ enabled: false }) };
      if (u.startsWith('/api/memory/atlas')) return ok({ memories: [], decisions: [], summary: {}, user_profile: {}, project_profiles: { 'alpha-core': {} } });
      if (u.startsWith('/api/channels/status')) return ok({ channels: [], im_sessions: [], doctors: {} });
      if (u.startsWith('/api/plugins')) return ok({ plugins: [] });
      if (u.startsWith('/api/vault/status')) return ok({ initialized: false, unlocked: false, pending_requests: [] });
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: {} });
      if (u.startsWith('/api/v1/feed/memory-diffs')) return ok({ batches: [] });
      if (u.startsWith('/api/v1/dream/config')) return ok({ config: { enabled: true }, scheduler: {}, runners: {} });
      if (u.startsWith('/api/v1/dream/runs')) return ok({ runs: [] });
      return ok({});
    };
  },
});

async function run() {
  const w = dom.window;
  const doc = w.document;
  await new Promise((r) => setTimeout(r, 260));
  const tab = doc.getElementById('tab-agents');

  // 1. Tab 1 (Local Agent): 9 clients, badges, scope pill, 1-click install-all
  const segLabels = Array.from(tab.querySelectorAll('.chub-tab-bar .md-seg-btn')).map((b) => b.textContent.trim());
  const localFilled = Array.from(tab.querySelectorAll('.md-btn--filled')).map((b) => b.textContent.trim());
  const clientIds = Array.from(tab.querySelectorAll('.agent-card')).map((c) => c.dataset.clientId);
  const tab1Text = tab.textContent || '';
  const hasAllBadges = !tab1Text.includes('未安装') && ['已安装', '未检测到', '已接入', '有新版', '记忆 · 知识库 · Vault T1'].every((s) => tab1Text.includes(s));

  tab.querySelector('[data-chub-action="install-all-local"]')?.click();
  await new Promise((r) => setTimeout(r, 80));
  const installAllCalled = w.__calls.some((c) => c.method === 'POST' && c.url === '/api/v1/connect/local/install-all');

  // 2. Tab 2 (Cloud Agent · Remote MCP): Privacy banner, tunnel selector, start, 4 cards, mint token, revoke, stop
  tab.querySelector('[data-chub-action="set-tab"][data-chub-tab="remote"]')?.click();
  await new Promise((r) => setTimeout(r, 40));
  const privacyBannerTxt = tab.querySelector('.chub-privacy-banner')?.textContent?.trim() || '';
  const cloudCardNames = Array.from(tab.querySelectorAll('.chub-cloud-card .chub-cloud-name')).map((el) => el.textContent.trim());
  const cloudProtocols = Array.from(tab.querySelectorAll('.chub-cloud-card .chub-scope-pill')).map((el) => el.textContent.trim());
  const cloudStepsText = Array.from(tab.querySelectorAll('.chub-cloud-card .chub-step-list li')).map((el) => el.textContent.trim()).join(' | ');
  const existingGrantChips = Array.from(tab.querySelectorAll('.chub-grant-row[data-grant-id="gr_existing"] .chip')).map((el) => el.textContent.trim());
  const formattedObjErr = w._formatInstallError({ client_id: 'zed', error: 'config write denied' });

  const assert = require('node:assert/strict');
  const chub = w._getChubState();
  chub.overview.remote.tunnel_mode = "none";
  w.renderAgents();
  const mode = () => doc.getElementById('chubTunnelMode');
  const start = () => tab.querySelector('[data-chub-action="remote-start"]');
  assert.equal(mode().value, "cloudflared");
  assert.match(start().textContent, /Cloudflare.*公网/);
  assert.ok(!mode().closest("details").open);
  assert.equal(tab.querySelectorAll(".chub-cloud-card[open]").length, 0);
  assert.ok(tab.querySelector('[data-preset-id="grok"]').disabled);
  chub.overview.remote.cloudflared_available = false;
  w.renderAgents();
  assert.equal(start(), null);
  assert.ok(mode().closest("details").open);
  chub.overview.remote.tailscale_available = true;
  w.renderAgents();
  assert.equal(mode().value, 'tailscale');
  mode().value = 'none';
  mode().dispatchEvent(new w.Event('change', { bubbles: true }));
  assert.match(start().textContent, /本机调试/);
  chub.overview.remote.cloudflared_available = true;
  w.renderAgents();
  assert.equal(mode().value, 'none');
  assert.equal(w.__calls.filter(c=>c.method==='POST' && c.url.includes('/remote/')).length, 0);
  chub.overviewError = true;
  w.renderAgents();
  assert.equal(start(), null);
  assert.match(tab.textContent, /无法读取云端状态/);
  chub.overviewError = false;
  w.renderAgents();
  mode().closest('details').open = true;
  // Switch tunnel mode to custom -> custom URL input appears, then back to cloudflared
  const selTunnel = doc.getElementById('chubTunnelMode');
  selTunnel.value = 'custom';
  selTunnel.dispatchEvent(new w.Event('change', { bubbles: true }));
  const customInputVisible = Boolean(doc.getElementById('chubCustomPublicUrl'));
  const selTunnel2 = doc.getElementById('chubTunnelMode');
  selTunnel2.value = 'cloudflared';
  selTunnel2.dispatchEvent(new w.Event('change', { bubbles: true }));

  // Start Remote MCP
  tab.querySelector('[data-chub-action="remote-start"]')?.click();
  await new Promise((r) => setTimeout(r, 80));
  assert.equal(w.__calls.find(c=>c.url.endsWith('/remote/start')).body.tunnel_mode, 'cloudflared');
  assert.equal(w.__calls.filter(c=>c.url.endsWith('/remote/token')).length, 0);
  assert.ok(mode().closest('details').open);
  assert.ok(tab.querySelector('[data-cloud-preset="claude_ai"]').textContent.includes('记忆写入'));
  tab.querySelectorAll('[data-chub-change="custom-scope"]:checked').forEach(el=>el.click());
  tab.querySelector('[data-chub-action="mint-custom-token"]').click();
  assert.equal(w.__calls.filter(c=>c.url.endsWith('/remote/token')).length, 0);
  const endpointUrlShown = tab.querySelector('.chub-endpoint-url')?.textContent?.trim() || '';

  // Mint token on Grok card -> shows one-time token banner, copies token, and preserves read-only preset scopes
  tab.querySelector('[data-chub-action="mint-token"][data-preset-id="grok"]')?.click();
  await new Promise((r) => setTimeout(r, 80));
  const grokTokenCall = w.__calls.find((c) => c.method === 'POST' && c.url === '/api/v1/connect/remote/token');
  const mintedBannerToken = tab.querySelector('.chub-token-val')?.textContent?.trim() || '';
  const grokGrantChips = Array.from(tab.querySelectorAll('.chub-grant-row[data-grant-id="gr_grok_1"] .chip')).map((el) => el.textContent.trim());
  const grantsCountAfterMint = tab.querySelectorAll('.chub-grant-row').length;
  const auditRowCount = tab.querySelectorAll('.chub-audit-row').length;

  // Revoke newly minted grant
  tab.querySelector('[data-chub-action="revoke-grant"][data-grant-id="gr_grok_1"]')?.click();
  await new Promise((r) => setTimeout(r, 80));
  const grantsCountAfterRevoke = tab.querySelectorAll('.chub-grant-row').length;
  const revokeCalled = w.__calls.some((c) => c.method === 'DELETE' && c.url === '/api/v1/connect/remote/grants/gr_grok_1');

  // Stop Remote MCP
  tab.querySelector('[data-chub-action="remote-stop"]')?.click();
  await new Promise((r) => setTimeout(r, 80));
  const stopCalled = w.__calls.some((c) => c.method === 'POST' && c.url === '/api/v1/connect/remote/stop');

  // Temporary handoff is a secondary local action. Never write during preview.
  const action = a => tab.querySelector('[data-chub-action="' + a + '"]');
  const choose = (k, v) => {
    const control = tab.querySelector('[data-chub-change="brief-' + k + '"]');
    control.value = v;
    control.dispatchEvent(new w.Event('change', { bubbles:true }));
  };
  const tick = () => new Promise(resolve => setTimeout(resolve, 40));
  tab.querySelector('[data-chub-tab="local"]').click();
  tab.querySelector('[data-ag-action="more-local"]').click();
  tab.querySelector('#agLocalActions [data-chub-tab="portable"]').click();
  const disabledWithoutScope = action('export-brief').disabled;
  choose('preset', 'full');
  const projSel = doc.getElementById('chubBriefProject');
  projSel.value = 'alpha-core';
  projSel.dispatchEvent(new w.Event('change', { bubbles: true }));
  tab.querySelector('[data-chub-action="export-brief"]')?.click();
  await new Promise((r) => setTimeout(r, 80));

  const briefCall = w.__calls.find((c) => c.method === 'POST' && c.url === '/api/v1/connect/brief/export');
  const briefStatsTxt = tab.querySelector('.chub-brief-stats')?.textContent?.trim() || '';
  const briefPreviewTxt = tab.querySelector('.chub-brief-pre')?.textContent?.trim() || '';

  const copiedBefore = w.__copied.length;
  const notices = [];
  w.showToast = text => notices.push(text);
  w.__overrideBrief = 'Changed export';
  action('copy-brief').click();
  await tick();
  const rechecked = w.__copied.length === copiedBefore &&
    tab.querySelector('.chub-brief-pre').textContent === 'Changed export';
  action('copy-brief').click();
  await tick();
  const copiedOnce = w.__copied.length === copiedBefore + 1 && w.__copied.at(-1) === 'Changed export';
  w.navigator.clipboard.writeText = async () => { throw Error('denied'); };
  action('copy-brief').click();
  await tick();
  const denied = notices.at(-1)?.includes('请手动复制') && !!tab.querySelector('.chub-brief-pre');
  choose('target', 'agents_md');
  const cleared = !action('copy-brief') && !tab.querySelector('.chub-brief-pre');
  w.__delayBrief = true;
  action('export-brief').click();
  await tick();
  choose('project', '');
  choose('project', 'alpha-core');
  w.__finishBrief();
  await tick();
  const ignoredLate = !action('copy-brief') && !action('export-brief').disabled;
  tab.querySelector('[data-chub-tab="local"]').click();
  const returned = !!tab.querySelector('[role="tab"][data-chub-tab="local"][aria-selected="true"]');

  console.log(JSON.stringify({
    errs: w.__errs,
    xssTriggered: w.__xssTriggered,
    segLabels,
    localFilled,
    clientIds,
    hasAllBadges,
    installAllCalled,
    privacyBannerTxt,
    cloudCardNames,
    cloudProtocols,
    cloudStepsText,
    existingGrantChips,
    grokGrantChips,
    formattedObjErr,
    customInputVisible,
    endpointUrlShown,
    grokTokenScopes: grokTokenCall?.body?.scopes || null,
    mintedBannerToken,
    grantsCountAfterMint,
    auditRowCount,
    grantsCountAfterRevoke,
    revokeCalled,
    stopCalled,
    disabledWithoutScope, rechecked, copiedOnce, denied, cleared, ignoredLate, returned,
    briefCallBody: briefCall?.body || null,
    briefStatsTxt,
    briefPreviewTxt,
    copied: w.__copied,
  }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom_script(tmp_path, "agents_connect_hub", script)
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"
    assert out["xssTriggered"] is False
    assert len(out["segLabels"]) == 3
    assert "本机 Agent" in out["segLabels"][0]
    assert "云端 Agent" in out["segLabels"][1]
    assert "Skills" in out["segLabels"][2]
    assert out["localFilled"] == ["测试连接"]
    assert len(out["clientIds"]) == 9
    assert {"gemini_cli", "opencode", "zed"}.issubset(set(out["clientIds"]))
    assert out["hasAllBadges"] is True
    assert out["installAllCalled"] is True
    assert "仅开放允许共享的记忆与知识库" in out["privacyBannerTxt"]
    assert "加密资料库密码/密钥" in out["privacyBannerTxt"]
    assert out["cloudCardNames"] == [
        "Grok / Grok Bot",
        "Meta Muse",
        "Claude.ai (Web / iOS)",
        "ChatGPT Connectors",
        "其他助手 · 自定义权限",
    ]
    assert len(out["cloudProtocols"]) == 4
    assert all("remote_mcp" not in p for p in out["cloudProtocols"])
    assert "`" not in out["cloudStepsText"]
    assert out["existingGrantChips"] == ["Claude.ai"]
    assert out["grokGrantChips"] == []
    assert out["formattedObjErr"] == "zed: config write denied"
    assert out["customInputVisible"] is True
    assert out["endpointUrlShown"] == "https://live-demo.trycloudflare.com/mcp"
    assert out["grokTokenScopes"] == ["memories:read", "knowledge:read"]
    assert out["mintedBannerToken"] == "rm_cloud_secret_once_xyz123"
    assert "rm_cloud_secret_once_xyz123" in out["copied"]
    assert out["grantsCountAfterMint"] == 2
    assert out["auditRowCount"] == 1
    assert out["grantsCountAfterRevoke"] == 1
    assert out["revokeCalled"] is True
    assert out["stopCalled"] is True
    assert out["briefCallBody"] == {
        "preset": "full",
        "max_tokens": 4000,
        "project": "alpha-core",
        "target_agent": "generic_cloud",
        "format": "markdown",
    }
    assert "12 条记忆 · 3 条决策 · 4 篇知识" in out["briefStatsTxt"]
    assert "已脱敏" in out["briefStatsTxt"]
    assert "# Portable Context Brief" in out["briefPreviewTxt"]
    assert not any("Portable Context Brief" in s for s in out["copied"])
    for flag in ("disabledWithoutScope", "rechecked", "copiedOnce", "denied", "cleared", "ignoredLate", "returned"):
        assert out[flag], flag
