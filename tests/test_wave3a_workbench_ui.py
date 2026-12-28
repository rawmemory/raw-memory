"""Wave 3A Unified Workbench Frontend verification tests.

Covers:
- UI-P0-1: Mobile 390px Pure-Markdown Memory topbar stacking & clickable `+ 记一条`
- UI-P0-2: Mobile 390px Agents cards zero right-clipping & visible CTAs
- UI-P1-1: Truthful Today right-rail status banner (never `正常运转` with failing/stale sources)
- UI-P1-2: Shift-Left Privacy UI cleanup (`REC-319`) across channels, today, agents/plugins, knowledge
- UI-P1-3: Defer `/api/debug/overview` off Today load, curate sidebar projects, normalize version tags
- UI-P1-4 & UI-P2: Localize MEMORY.md blockquote, Vault `birth_date` dedup + short-mask + bottom padding,
  Warehouse 440px `@container` breakpoint, Agents pill dedup & humanized `Backend.max_conn reached` error.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from context_eval.workbench import _render_workbench_html

_ASSETS_DIR = Path(__file__).resolve().parents[1] / "packages" / "eval" / "src" / "context_eval" / "workbench_assets"
_CSS_PATH = _ASSETS_DIR / "workbench.css"
_MODIFIED_JS = (
    "memory_atlas.js",
    "agents_plugins.js",
    "core.js",
    "today.js",
    "channels.js",
    "knowledge.js",
    "vault.js",
)


def _find_jsdom_node_modules() -> Path | None:
    repo_root = Path(__file__).resolve().parents[1]
    direct = repo_root / "extensions" / "browser" / "node_modules"
    if (direct / "jsdom").exists():
        return direct
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=5.0,
        )
        if res.returncode == 0 and res.stdout.strip():
            common_git = Path(res.stdout.strip())
            if not common_git.is_absolute():
                common_git = (repo_root / common_git).resolve()
            cand = common_git.parent / "extensions" / "browser" / "node_modules"
            if (cand / "jsdom").exists():
                return cand
    except Exception:
        pass
    return None


def _run_jsdom(tmp_path: Path, name: str, script: str) -> dict:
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


def test_wave3a_js_syntax_and_zero_inline_handlers() -> None:
    node_bin = shutil.which("node")
    assert node_bin, "node binary required"
    inline_re = re.compile(r"\bon(?:click|change|input|keydown|dblclick)\s*=", re.IGNORECASE)
    for fn in _MODIFIED_JS:
        js_path = _ASSETS_DIR / fn
        chk = subprocess.run([node_bin, "--check", str(js_path)], capture_output=True, text=True, timeout=10.0)
        assert chk.returncode == 0, f"Syntax error in {fn}: {chk.stderr}"
        src = js_path.read_text(encoding="utf-8")
        assert not inline_re.search(src), f"Unexpected inline event handler in {fn}"


def test_wave3a_css_responsive_and_polish_guards() -> None:
    css = _CSS_PATH.read_text(encoding="utf-8")

    # UI-P0-1: .mv2-header-inner keeps 1120px desktop alignment, wraps cleanly, and stacks on <=720px
    mv2_m = re.search(r"\.mv2-header-inner\s*\{([^}]*)\}", css)
    assert mv2_m and "max-width: 1120px" in mv2_m.group(1)
    assert "flex-wrap: wrap" in mv2_m.group(1)
    assert "@media (max-width: 720px)" in css
    assert ".mv2-header-acts [data-ma-action=\"md-open-create\"] { margin-left: auto; }" in css
    pending_m = re.search(r"\.mdm-pending-chip\s*\{([^}]*)\}", css)
    assert pending_m and "white-space: nowrap" in pending_m.group(1)

    # UI-P0-2: Mobile 390px app-shell & agent-grid use minmax(0, 1fr) and agent-card constrains width
    assert re.search(r"@media\s*\(max-width:\s*860px\)[\s\S]{0,200}grid-template-columns:\s*minmax\(0,\s*1fr\)", css)
    assert re.search(r"@media\s*\(max-width:\s*780px\)\s*\{\s*\.agent-stat-grid,\s*\.agent-grid,[^}]*minmax\(0,\s*1fr\)", css)
    card_m = re.search(r"\.agent-card\s*\{([^}]*)\}", css)
    assert card_m and "min-width: 0" in card_m.group(1) and "max-width: 100%" in card_m.group(1)
    head_m = re.search(r"\.ag-client-head\s*\{([^}]*)\}", css)
    assert head_m and "flex-wrap: wrap" in head_m.group(1)

    # UI-P1-1: Today status tag has degraded warn/error styles
    assert ".hb-status-tag.is-error" in css
    assert ".hb-status-tag.is-warn" in css

    # UI-P2: Warehouse @container wrap breakpoint widened 360px -> 440px, Vault has bottom scroll padding
    assert "@container warehouse (max-width: 440px)" in css
    assert "@container warehouse (max-width: 360px)" not in css
    assert re.search(r"#tab-vault\.view\s*\{[^}]*padding-bottom:\s*(?:7\d|8\d|9\d)px", css)


def test_wave3a_memory_mobile_topbar_and_toc_localization_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

const mdIndex = {
  enabled: true,
  layout: 'plan-d-shallow',
  root: '/virtual/memory',
  memory_md_lines: 64,
  memory_md_cap: 200,
  memory_md: [
    '---',
    'type: memory_index',
    'layout: plan-d-shallow',
    '---',
    '',
    '# Memory',
    '',
    '> Shared Markdown memory index (`plan-d-shallow`). Open linked files directly; L0 provenance lives in `.raw-memory-manifest.json`.',
    '',
    '## Projects',
    '- [raw-memory](projects/raw-memory/README.md) — Core local context engine',
  ].join('\n'),
  groups: {
    projects: [
      { id: 'p1', rel_path: 'projects/raw-memory/README.md', title: 'raw-memory', summary: 'Core', kind: 'project', project: 'raw-memory', status: 'active' },
    ],
    user: [],
    decisions: [],
    archive: [],
  },
  counts: { active: 51, archived: 4, pending_review: 14, projects: 1 },
};

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#memory',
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
      if (u.startsWith('/api/v2/md-memory/index')) return ok(mdIndex);
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: {} });
      if (u.startsWith('/api/channels/status')) return ok({ channels: [], im_sessions: [] });
      if (u.startsWith('/api/agents/status')) return ok({ clients: [], connected_count: 0 });
      if (u.startsWith('/api/plugins')) return ok({ plugins: [], registries: [] });
      if (u.startsWith('/api/vault/status')) return ok({ initialized: false, unlocked: false });
      return ok({});
    };
  },
});

(async () => {
  const w = dom.window;
  const doc = w.document;
  await new Promise((r) => setTimeout(r, 220));

  const tab = doc.getElementById('tab-memory');
  const actsWrap = tab.querySelector('.mv2-header-r .mv2-header-acts');
  const createBtn = actsWrap?.querySelector('[data-ma-action="md-open-create"]');
  const pendingChip = tab.querySelector('.mv2-header-l .mdm-pending-chip');
  const tools = tab.querySelector('.mdm-topbar .mdm-tools');
  const assert = require("node:assert/strict");
  assert.equal(tools.open, false);
  assert.deepEqual(Array.from(tools.querySelectorAll("button"), e => e.dataset.maAction),
    ["memory-review", "project-profiles", "md-reveal", "md-reindex"]);
  const toggle = tools.querySelector("summary");
  toggle.click();
  assert.equal(tools.open, true);
  toggle.dispatchEvent(new w.KeyboardEvent("keydown", {key:"Escape", bubbles:true}));
  assert.equal(tools.open, false);
  assert.equal(doc.activeElement, toggle);
  const zhProseText = tab.querySelector('.mdm-prose')?.textContent || '';
  const zhChipsText = tab.querySelector('.mdm-meta-chips')?.textContent || '';

  // Switch to source mode -> raw MEMORY.md preserved verbatim
  tab.querySelector('[data-ma-action="md-set-read-mode"][data-value="source"]')?.click();
  const sourceText = tab.querySelector('.mdm-pre')?.textContent || '';
  tab.querySelector('[data-ma-action="md-set-read-mode"][data-value="rendered"]')?.click();

  // Switch UI lang to English -> clean English blockquote
  doc.documentElement.lang = 'en';
  w.renderMemory();
  const enProseText = tab.querySelector('.mdm-prose')?.textContent || '';
  const enChipsText = tab.querySelector('.mdm-meta-chips')?.textContent || '';

  // Clicking '+ 记一条' opens create form
  tab.querySelector('[data-ma-action="md-open-create"]')?.click();
  const createFormOpen = Boolean(tab.querySelector('#ma_md_new_title'));

  console.log(JSON.stringify({
    errs: w.__errs,
    hasActsWrap: Boolean(actsWrap),
    createBtnLabel: createBtn?.textContent?.trim() || '',
    pendingLabel: pendingChip?.textContent?.trim() || '',
    zhProseText,
    zhChipsText,
    sourceHasRawLayout: sourceText.includes('plan-d-shallow'),
    enProseText,
    enChipsText,
    createFormOpen,
  }));
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom(tmp_path, "wave3a_memory", script)
    assert out["errs"] == []
    assert out["hasActsWrap"] is True
    assert out["createBtnLabel"] == "+ 记一条"
    assert out["pendingLabel"] == "等你确认 14"
    assert "打开一条记忆，查看原始依据或直接编辑本地文件。" in out["zhProseText"]
    assert "Shared Markdown memory index" not in out["zhProseText"]
    assert "plan-d-shallow" not in out["zhProseText"]
    assert ".raw-memory-manifest.json" not in out["zhProseText"]
    assert "plan-d-shallow" not in out["zhChipsText"]
    assert "纯 Markdown 目录" in out["zhChipsText"]
    assert out["sourceHasRawLayout"] is True
    assert "Local Markdown memory index" in out["enProseText"]
    assert "plan-d-shallow" not in out["enProseText"]
    assert "Markdown Index" in out["enChipsText"]
    assert out["createFormOpen"] is True


def test_wave3a_agents_pills_and_plugins_shift_left_and_error_humanization_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#agents',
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
      if (u.startsWith('/api/agents/status')) {
        return ok({
          connected_count: 2,
          installed_count: 3,
          clients: [
            { id: 'antigravity', name: 'Antigravity', vendor: 'Google', installed: true, detected: true, connected: true, needs_upgrade: true, scope_summary: '记忆 · 知识库 · Vault T1', restart_hint: '重启生效' },
            { id: 'claude_code', name: 'Claude Code', vendor: 'Anthropic', installed: true, detected: true, connected: true, needs_upgrade: false, scope_summary: '仅记忆简报', restart_hint: '新开会话' },
            { id: 'codex', name: 'Codex', vendor: 'OpenAI', installed: true, detected: true, connected: false, scope_summary: '记忆 · 知识库 · Vault T1', restart_hint: '重启 Codex' },
            { id: 'cursor', name: 'Cursor', vendor: 'Anysphere', installed: false, detected: false, connected: false, scope_summary: '记忆 · 知识库 · Vault T1', restart_hint: '重启 Cursor' },
          ],
          tools: [{ name: 'recall_memory', desc: 'Recall', mode: 'read' }],
        });
      }
      if (u.startsWith('/api/v1/connect/overview')) {
        return ok({ ok: true, local: { connected_count: 2 }, remote: { running: false, active_grants_count: 0 }, sources: { active_count: 3, items: [] }, skills: { total: 2 } });
      }
      if (u.startsWith('/api/plugins/registries/catalog')) {
        return { ok: false, status: 503, json: async () => ({ detail: '无法获取社区目录 (Backend.max_conn reached)，请检查网络或地址是否正确' }) };
      }
      if (u.startsWith('/api/plugins')) {
        return ok({
          builtin_modules: [
            { id: 'builtin-browser', origin: 'official', name: '浏览器', author: 'Raw Memory', description: '浏览器采集', source_namespace: 'browser', enabled: true, toggleable: true, installed: true, default_privacy: 'shareable', effective_privacy: 'shareable', counts: { total: 100 } },
          ],
          plugins: [
            { id: 'wechat-conn', origin: 'community', name: '微信', author: 'Community', version: '0.4.6', description: '微信连接器', source_namespace: 'im.wechat', enabled: true, installed: true, default_privacy: 'local_only', effective_privacy: 'local_only', counts: { total: 50 }, actions: [] },
          ],
          registries: [{ url: 'https://raw.githubusercontent.com/demo/registry.json', name: '官方社区目录' }],
          broken_plugins: [],
        });
      }
      if (u.startsWith('/api/channels/status')) return ok({ channels: [], im_sessions: [] });
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: {} });
      if (u.startsWith('/api/v2/md-memory/index')) return ok({ enabled: false });
      if (u.startsWith('/api/memory/atlas')) return ok({ memories: [], decisions: [], summary: {} });
      if (u.startsWith('/api/vault/status')) return ok({ initialized: false, unlocked: false });
      return ok({});
    };
  },
});

(async () => {
  const w = dom.window;
  const doc = w.document;
  await new Promise((r) => setTimeout(r, 240));

  const agTab = doc.getElementById('tab-agents');
  const scopeNote = agTab.querySelector('.chub-local-scope-note')?.textContent?.trim() || '';
  const perCardScopePills = Array.from(agTab.querySelectorAll('.agent-card .chub-scope-pill')).map((el) => el.textContent.trim());
  const agyBadges = Array.from(agTab.querySelectorAll('.agent-card[data-client-id="antigravity"] .chub-client-badges .chip')).map((el) => el.textContent.trim());
  const codexBadges = Array.from(agTab.querySelectorAll('.agent-card[data-client-id="codex"] .chub-client-badges .chip')).map((el) => el.textContent.trim());
  const cursorBadges = Array.from(agTab.querySelectorAll('.agent-card[data-client-id="cursor"] .chub-client-badges .chip')).map((el) => el.textContent.trim());
  const footMetaHasInlineNowrap = Array.from(agTab.querySelectorAll('.ag-client-foot-meta')).some((el) => (el.getAttribute('style') || '').includes('nowrap'));
  const footActsCount = agTab.querySelectorAll('.ag-client-foot-acts').length;

  // Switch to Plugins market & trigger registry error
  w.switchTab('plugins');
  await new Promise((r) => setTimeout(r, 260));
  const plTab = doc.getElementById('tab-plugins');
  const plText = plTab.textContent || '';
  const privToggleCount = plTab.querySelectorAll('[data-pl-action="toggle-privacy"]').length;

  // Open detail view for community plugin -> also zero toggle-privacy
  plTab.querySelector('[data-pl-action="select-detail"][data-plugin-id="wechat-conn"]')?.click();
  await new Promise((r) => setTimeout(r, 40));
  const detailText = plTab.textContent || '';
  const detailPrivToggleCount = plTab.querySelectorAll('[data-pl-action="toggle-privacy"]').length;

  console.log(JSON.stringify({
    errs: w.__errs,
    scopeNote,
    perCardScopePills,
    agyBadges,
    codexBadges,
    cursorBadges,
    footMetaHasInlineNowrap,
    footActsCount,
    plHasRawMaxConn: plText.includes('Backend.max_conn'),
    plHasHumanizedCdnErr: plText.includes('连接繁忙'),
    privToggleCount,
    plHasLegacyAllowPill: plText.includes('允许 AI 读取'),
    detailPrivToggleCount,
    detailHasLegacyScopeTag: detailText.includes('当前可见范围'),
  }));
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom(tmp_path, "wave3a_agents_plugins", script)
    assert out["errs"] == []
    assert "记忆 · 知识库 · Vault T1" in out["scopeNote"]
    # Only custom non-default scope ('仅记忆简报') renders per-card pill
    assert out["perCardScopePills"] == ["仅记忆简报"]
    # Single non-redundant status chip per card
    assert out["agyBadges"] == ["有新版"]
    assert out["codexBadges"] == ["已安装"]
    assert out["cursorBadges"] == ["未检测到"]
    assert out["footMetaHasInlineNowrap"] is False
    assert out["footActsCount"] == 4
    # Plugins registry error humanized + Shift-Left privacy cleanup
    assert out["plHasRawMaxConn"] is False
    assert out["plHasHumanizedCdnErr"] is True
    assert out["privToggleCount"] == 0
    assert out["plHasLegacyAllowPill"] is False
    assert out["detailPrivToggleCount"] == 0
    assert out["detailHasLegacyScopeTag"] is False


def test_wave3a_today_banner_truth_and_shift_left_menu_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

const nowMs = Date.now();
let channelMode = 'healthy';
let healthMode = 'healthy';

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#today',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(w) {
    w.__errs = [];
    w.localStorage.setItem('rawmemory_quickstart_dismissed_v1', '1');
    w.addEventListener('error', (e) => w.__errs.push(String(e.message || e.error || 'err')));
    w.addEventListener('unhandledrejection', (e) => w.__errs.push(String(e.reason || 'rej')));
    w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    w.requestAnimationFrame = (fn) => setTimeout(() => fn(Date.now()), 0);
    w.cancelAnimationFrame = (id) => clearTimeout(id);
    w.navigator.clipboard = { writeText: async () => {} };
    w.fetch = async (url) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/channels/status')) {
        const wechatLastRun = channelMode === 'failing' ? { ok: false, status: 'error' } : { ok: true, status: 'ok' };
        return ok({
          channels: [
            { source: 'ai_chat', product_name: 'AI 对话', counts: { total: 100, last_t_start: nowMs - 1000 }, last_run: { ok: true } },
            { source: 'browser', product_name: '浏览器', counts: { total: 50, last_t_start: nowMs - 2000 }, last_run: { ok: true } },
            { source: 'im.wechat', product_name: '微信', counts: { total: 30, last_t_start: nowMs - 3000 }, last_run: wechatLastRun },
          ],
          im_sessions: [],
        });
      }
      if (u.startsWith('/api/v2/context/health')) {
        if (healthMode === 'stale') {
          return ok({
            dimensions: { ingestion: { failing_plugins: 0, stale_sources: ['clipboard'] } },
            alerts: [],
          });
        }
        return ok({
          dimensions: { ingestion: { failing_plugins: 0, stale_sources: [] } },
          alerts: [],
        });
      }
      if (u.startsWith('/api/v1/connect/overview')) {
        return ok({
          ok: true,
          sources: { active_count: 3, items: [{ id: 'ai_chat', label: 'AI 对话' }] },
          local: { connected_count: 1, connected_names: ['Codex'] },
        });
      }
      if (u.startsWith('/api/v1/feed/memory-diffs')) {
        return ok({
          batches: [{
            id: 'b1',
            created_at: nowMs - 1000,
            items: [{
              id: 'd1',
              memory_id: 'm1',
              target_kind: 'memory',
              kind: 'preference',
              title: '偏好验证卡片',
              body: '卡片正文内容',
              privacy: 'shareable',
              created_at: nowMs - 1000,
            }],
          }],
        });
      }
      if (u.startsWith('/api/v1/today/pulse')) return ok({ recall: { total_recalls: 10, active_memories: 5 }, rhythm: { streak_days: 7, days: [] }, recent_recalls: [] });
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: {} });
      if (u.startsWith('/api/agents/status')) return ok({ clients: [], connected_count: 1 });
      if (u.startsWith('/api/plugins')) return ok({ plugins: [], registries: [] });
      if (u.startsWith('/api/v2/md-memory/index')) return ok({ enabled: false });
      if (u.startsWith('/api/memory/atlas')) return ok({ memories: [], decisions: [], summary: {} });
      if (u.startsWith('/api/vault/status')) return ok({ initialized: false, unlocked: false, pending_requests: [] });
      if (u.startsWith('/api/v1/dream/config')) return ok({ config: { enabled: true }, scheduler: {}, runners: {} });
      if (u.startsWith('/api/v1/dream/runs')) return ok({ runs: [] });
      return ok({});
    };
  },
});

(async () => {
  const w = dom.window;
  const doc = w.document;
  await new Promise((r) => setTimeout(r, 260));

  const readRail = () => {
    const tag = doc.querySelector('#hb-rail-host .hb-status-tag');
    return {
      tagText: tag?.textContent?.trim() || '',
      tagCls: tag?.className || '',
      railText: doc.getElementById('hb-rail-host')?.textContent || '',
    };
  };

  // A. All healthy -> 正常运转 + 3 个数据源采集正常
  const healthyRail = readRail();

  // B. 1 failing channel -> MUST NOT show 正常运转 or 3 个数据源采集正常
  channelMode = 'failing';
  await w.reloadAll(false);
  await new Promise((r) => setTimeout(r, 120));
  const failingRail = readRail();

  // C. 0 failing + 1 stale source -> MUST NOT show 正常运转
  channelMode = 'healthy';
  healthMode = 'stale';
  await w.reloadAll(false);
  await w.loadContextHealth(true);
  await new Promise((r) => setTimeout(r, 120));
  const staleRail = readRail();

  // D. Shift-Left card pop-menu -> zero toggle-row-privacy / 切换为仅本机
  w.switchTab('memory-review');
  doc.querySelector('.hb-fcard [data-home-action="toggle-card-menu"]')?.click();
  const menuItems = Array.from(doc.querySelectorAll('.hb-card-pop .pop-item')).map((b) => b.textContent.trim());
  const hasPrivacyToggle = Boolean(doc.querySelector('[data-home-action="toggle-row-privacy"]'));

  console.log(JSON.stringify({
    errs: w.__errs,
    healthyRail,
    failingRail,
    staleRail,
    menuItems,
    hasPrivacyToggle,
  }));
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom(tmp_path, "wave3a_today", script)
    assert out["errs"] == []
    assert out["healthyRail"]["tagText"] == "正常运转"
    assert "is-ok" in out["healthyRail"]["tagCls"]
    assert "3 个数据源采集正常" in out["healthyRail"]["railText"]

    assert "正常运转" not in out["failingRail"]["tagText"]
    assert "is-error" in out["failingRail"]["tagCls"]
    assert "1 个数据源同步异常" in out["failingRail"]["railText"]
    assert "其余 2 个数据源正常" in out["failingRail"]["railText"]
    assert "3 个数据源采集正常" not in out["failingRail"]["railText"]

    assert "正常运转" not in out["staleRail"]["tagText"]
    assert "is-warn" in out["staleRail"]["tagCls"]
    assert "1 个数据源长时间未更新" in out["staleRail"]["railText"]

    assert out["hasPrivacyToggle"] is False
    assert out["menuItems"] == ["在记忆全景查看"]


def test_wave3a_defer_debug_overview_curate_sidebar_and_version_norm_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

let debugOverviewCalls = 0;
const rawSlugs = Array.from({ length: 120 }, (_, i) => ({ project: `raw-slug-${i}`, event_count: 500 - i }));

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#today',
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
      if (u.startsWith('/api/debug/overview')) {
        debugOverviewCalls += 1;
        return ok({ projects: rawSlugs });
      }
      if (u.startsWith('/api/v2/md-memory/index')) {
        return ok({
          enabled: true,
          layout: 'plan-d-shallow',
          root: '/virtual/memory',
          memory_md_lines: 20,
          memory_md_cap: 200,
          memory_md: '# Memory',
          groups: {
            projects: [
              { id: 'p1', rel_path: 'projects/raw-memory/README.md', title: 'raw-memory', kind: 'project', project: 'raw-memory', status: 'active' },
              { id: 'p2', rel_path: 'projects/heyso/README.md', title: 'heyso', kind: 'project', project: 'heyso', status: 'active' },
              { id: 'p3', rel_path: 'projects/zhiming/README.md', title: 'zhiming', kind: 'project', project: 'zhiming', status: 'active' },
            ],
            user: [],
            decisions: [],
            archive: [],
          },
          counts: { active: 3, archived: 0, pending_review: 0, projects: 3 },
        });
      }
      if (u.startsWith('/api/v1/app/update')) {
        return ok({ ok: true, current_version: '0.5.0b8', latest_version: 'v0.5.0-beta.9', update_available: true, dismissed: false });
      }
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: {} });
      if (u.startsWith('/api/channels/status')) return ok({ channels: [], im_sessions: [] });
      if (u.startsWith('/api/agents/status')) return ok({ clients: [], connected_count: 0 });
      if (u.startsWith('/api/plugins')) return ok({ plugins: [], registries: [] });
      if (u.startsWith('/api/vault/status')) return ok({ initialized: false, unlocked: false });
      if (u.startsWith('/api/v1/feed/memory-diffs')) return ok({ batches: [] });
      if (u.startsWith('/api/v1/dream/config')) return ok({ config: { enabled: true }, scheduler: {}, runners: {} });
      if (u.startsWith('/api/v1/dream/runs')) return ok({ runs: [] });
      return ok({});
    };
  },
});

(async () => {
  const w = dom.window;
  const doc = w.document;
  await new Promise((r) => setTimeout(r, 260));

  const callsOnTodayBoot = debugOverviewCalls;
  const sidebarProjsBefore = w.memoryProjectNames();

  // Open Settings modal -> check normalized current_version
  w.openSettingsModal();
  const settingsText = doc.getElementById('settingsModalBody')?.textContent || '';
  const updatePillText = doc.querySelector('[data-testid="sidebar-update-pill"]')?.textContent?.trim() || '';
  const fmtSamples = {
    b8: w._formatVersionTag('0.5.0b8'),
    vb8: w._formatVersionTag('v0.5.0b8'),
    beta9: w._formatVersionTag('v0.5.0-beta.9'),
    rc1: w._formatVersionTag('0.5.0rc1'),
    a2: w._formatVersionTag('0.5.0a2'),
    final: w._formatVersionTag('0.5.0'),
  };

  // Switch to Debug tab -> triggers lazy /api/debug/overview fetch
  w.switchTab('debug');
  await new Promise((r) => setTimeout(r, 140));
  const callsAfterDebug = debugOverviewCalls;
  const sidebarProjsAfter = w.memoryProjectNames();
  const moreBtnText = doc.querySelector('.sb-proj-more')?.textContent?.trim() || '';

  console.log(JSON.stringify({
    errs: w.__errs,
    callsOnTodayBoot,
    callsAfterDebug,
    sidebarProjsBefore,
    sidebarProjsAfter,
    moreBtnText,
    settingsText,
    updatePillText,
    fmtSamples,
  }));
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom(tmp_path, "wave3a_perf_sidebar_ver", script)
    assert out["errs"] == []
    assert out["callsOnTodayBoot"] == 0, "Initial Today load must NOT call /api/debug/overview"
    assert out["callsAfterDebug"] == 1, "Opening Debug tab must lazily fetch /api/debug/overview"
    assert sorted(out["sidebarProjsBefore"]) == ["heyso", "raw-memory", "zhiming"]
    assert sorted(out["sidebarProjsAfter"]) == ["heyso", "raw-memory", "zhiming"]
    assert out["moreBtnText"] == "", "Raw event slugs must NOT inflate sidebar project count"
    assert out["fmtSamples"] == {
        "b8": "v0.5.0-beta.8",
        "vb8": "v0.5.0-beta.8",
        "beta9": "v0.5.0-beta.9",
        "rc1": "v0.5.0-rc.1",
        "a2": "v0.5.0-alpha.2",
        "final": "v0.5.0",
    }
    assert "v0.5.0-beta.8" in out["settingsText"]
    assert "v0.5.0b8" not in out["settingsText"]
    assert "v0.5.0-beta.9" in out["updatePillText"]


def test_wave3a_warehouse_and_knowledge_shift_left_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

const knowledgeConfigPosts = [];

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#warehouse',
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
    w.fetch = async (url, init) => {
      const u = String(url);
      const method = String((init && init.method) || 'GET').toUpperCase();
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/channels/warehouse-summary')) {
        return ok({
          total_events: 120,
          effective_events: 90,
          total_chars: 24000,
          streak_days: 30,
          week_new_events: 12,
          distilled_memories: 51,
          recommended_window: '30d',
          sources: [
            { source: 'im.wechat', label: '微信', total: 100, effective: 70, effective_rate: 0.7, local_only: 10, expired: 10, filtered_short: 10, enabled: true, health_state: 'live', health_label: '实时', ui_views: ['im_threads'], im_summary: { total_sessions: 250, allowed_sessions: 41, local_only_sessions: 209 }, days_30: [] },
          ],
        });
      }
      if (u.startsWith('/api/channels/status')) {
        return ok({
          channels: [
            { source: 'im.wechat', product_name: '微信', enabled: true, is_plugin: true, plugin_id: 'wechat', ui_views: ['im_threads'], counts: { total: 100 } },
          ],
          im_sessions: [
            { source: 'im.wechat', session_id: 's1', session_name: 'Core Team', message_count: 20, privacy_tier: 'shareable', is_group: true },
          ],
        });
      }
      if (u.startsWith('/api/v1/knowledge/config') && method === 'POST') {
        knowledgeConfigPosts.push(JSON.parse(init.body || '{}'));
        return ok({ ok: true, config: { include_ai_chat: true, include_voice_clusters: true, include_browser_reads: true } });
      }
      if (u.startsWith('/api/v1/knowledge/vault/config') && method === 'POST') {
        return ok({ ok: true, config: {} });
      }
      if (u.startsWith('/api/v1/knowledge/vault/overview')) {
        // Notice: local_only_channels_enabled intentionally ABSENT from backend payload
        return ok({
          ok: true,
          configured: true,
          config: { vault_path: '/tmp/kn-vault', trigger_mode: 'manual', runner_mode: 'auto' },
          context_config: { include_ai_chat: true, include_voice_clusters: true, include_browser_reads: true, browser_min_chars: 500 },
          pages: [],
          counts: { total: 0 },
          inbox: { items: [], raw_candidates: [] },
        });
      }
      if (u.startsWith('/api/v1/knowledge/status')) {
        return ok({
          ok: true,
          config: { enabled: true, include_ai_chat: true, include_voice_clusters: true, include_browser_reads: true },
          vault: { configured: true, vault_path: '/tmp/kn-vault' },
        });
      }
      if (u.startsWith('/api/v1/knowledge/cards')) return ok({ items: [], total: 0, draft_count: 0, archived_count: 0 });
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: {} });
      if (u.startsWith('/api/agents/status')) return ok({ clients: [], connected_count: 0 });
      if (u.startsWith('/api/plugins')) return ok({ plugins: [], registries: [] });
      if (u.startsWith('/api/v2/md-memory/index')) return ok({ enabled: false });
      if (u.startsWith('/api/memory/atlas')) return ok({ memories: [], decisions: [], summary: {} });
      if (u.startsWith('/api/vault/status')) return ok({ initialized: false, unlocked: false });
      return ok({});
    };
  },
});

(async () => {
  const w = dom.window;
  const doc = w.document;
  await new Promise((r) => setTimeout(r, 240));
  w.switchTab('warehouse');
  await new Promise((r) => setTimeout(r, 120));

  const whText = doc.getElementById('tab-warehouse')?.textContent || '';
  w.openWarehouseConfig('im.wechat');
  const whModalText = doc.getElementById('whConfigModalBody')?.textContent || '';
  w.closeWarehouseConfig();

  // Switch to Knowledge tab -> open settings popover -> verify knCfgPrivateEnabled removed & save omits local_only keys
  w.switchTab('knowledge');
  await new Promise((r) => setTimeout(r, 160));
  doc.querySelector('#tab-knowledge [data-kn-action="toggle-settings"]')?.click();
  const knSettingsEl = doc.querySelector('#tab-knowledge .kn-settings-pop');
  const knHasPrivateChk = Boolean(doc.getElementById('knCfgPrivateEnabled'));
  const knSettingsText = knSettingsEl?.textContent || '';
  doc.querySelector('#tab-knowledge [data-kn-action="vault-save-settings"]')?.click();
  await new Promise((r) => setTimeout(r, 80));

  console.log(JSON.stringify({
    errs: w.__errs,
    whHasQuarantineLegend: whText.includes('浅色 隔离'),
    whHasFilteredLegend: whText.includes('浅色 已过滤'),
    whHasLegacyReleasedRatio: whText.includes('已放行'),
    whHasSessionCount: whText.includes('250 个会话'),
    whModalHasLegacyAllowlistCopy: whModalText.includes('AI 放行名单') || whModalText.includes('已放行'),
    whModalHasCaptureCopy: whModalText.includes('后续采集的会话') && whModalText.includes('已有记录不变'),
    knHasPrivateChk,
    knHasPrivateLabel: knSettingsText.includes('私密/社交会话按白名单纳入'),
    knowledgeConfigPosts,
  }));
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom(tmp_path, "wave3a_shift_left", script)
    assert out["errs"] == []
    assert out["whHasQuarantineLegend"] is False
    assert out["whHasFilteredLegend"] is True
    assert out["whHasLegacyReleasedRatio"] is False
    assert out["whHasSessionCount"] is True
    assert out["whModalHasLegacyAllowlistCopy"] is False
    assert out["whModalHasCaptureCopy"] is True
    assert out["knHasPrivateChk"] is False
    assert out["knHasPrivateLabel"] is False
    assert len(out["knowledgeConfigPosts"]) == 1
    assert "local_only_channels_enabled" not in out["knowledgeConfigPosts"][0]
    assert "local_only_title_allowlist" not in out["knowledgeConfigPosts"][0]


def test_wave3a_vault_birth_date_dedup_and_short_mask_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#vault',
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
      if (u.startsWith('/api/vault/status')) {
        return ok({
          initialized: true,
          unlocked: false,
          pending_requests: [],
          pending_requests_count: 0,
          agent_readable: {
            by_record: [
              {
                record_id: 'rec_id_card',
                subject_id: 'self',
                kind: 'identity_doc',
                fields: {
                  birth_date: '1999-05-10',
                  gender: '男',
                  holder_name: '张三丰',
                },
              },
              {
                record_id: 'rec_profile',
                subject_id: 'self',
                kind: 'person_profile',
                fields: {
                  birth_date: '1999-**-**',
                  emails: [{ label: '个人主力', address: 'alice@example.com' }],
                },
              },
            ],
          },
        });
      }
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: {} });
      if (u.startsWith('/api/channels/status')) return ok({ channels: [], im_sessions: [] });
      if (u.startsWith('/api/agents/status')) return ok({ clients: [], connected_count: 0 });
      if (u.startsWith('/api/plugins')) return ok({ plugins: [], registries: [] });
      if (u.startsWith('/api/v2/md-memory/index')) return ok({ enabled: false });
      if (u.startsWith('/api/memory/atlas')) return ok({ memories: [], decisions: [], summary: {} });
      return ok({});
    };
  },
});

(async () => {
  const w = dom.window;
  const doc = w.document;
  await new Promise((r) => setTimeout(r, 240));
  w.switchTab('vault');
  await new Promise((r) => setTimeout(r, 120));

  const tab = doc.getElementById('tab-vault');
  const chips = Array.from(tab.querySelectorAll('.vault-locked-group .row .chip')).map((c) => c.textContent.trim());
  const birthCount = chips.filter((c) => c === '出生日期').length;
  const tabText = tab.textContent || '';
  const singleCharMask = w._maskVaultText('男');

  console.log(JSON.stringify({
    errs: w.__errs,
    birthCount,
    singleCharMask,
    hasLeakedMaleMask: tabText.includes('男***'),
    chips,
  }));
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom(tmp_path, "wave3a_vault", script)
    assert out["errs"] == []
    assert out["birthCount"] == 1, f"Expected deduplicated 出生日期 (1), got {out['birthCount']} ({out['chips']})"
    assert out["singleCharMask"] == "***"
    assert out["hasLeakedMaleMask"] is False
