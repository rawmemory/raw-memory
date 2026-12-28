"""Tests for REC-146: Quiet Detached Sidebar with More Disclosure, Single-Layer Today & Vault M3 Alignment."""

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
_HTML_PATH = _ASSETS_DIR / "index.html"
_CORE_JS = _ASSETS_DIR / "core.js"
_TODAY_JS = _ASSETS_DIR / "today.js"
_VAULT_JS = _ASSETS_DIR / "vault.js"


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


def test_workbench_restores_plugin_deeplinks_and_ignores_unknown_views(tmp_path: Path) -> None:
    manifest = Path(__file__).resolve().parents[1] / "plugins/context-hub/plugin.json"
    routes = list(json.loads(manifest.read_text(encoding="utf-8"))["deeplinks"].values())
    routes.extend(["/#/organize", "/#/capture-health"])
    script = r"""
const { JSDOM } = require("jsdom");
const { html } = JSON.parse(require("fs").readFileSync(process.argv[1], "utf8"));
const dom = new JSDOM(html, {
  url: "http://127.0.0.1:8765/#memory",
  runScripts: "dangerously",
  pretendToBeVisual: true,
  beforeParse(win) {
    win.fetch = () => new Promise(() => {});
    win.matchMedia = () => ({ matches: false, addEventListener() {} });
  }
});
const w = dom.window;
const visible = {};
for (const route of ROUTES) {
  w.history.replaceState(null, "", route);
  w.restoreRouteFromHash();
  visible[route] = Array.from(w.document.querySelectorAll("section.view:not(.hidden)"), el => el.id);
}
dom.window.close();
console.log(JSON.stringify(visible));
"""
    unknown = "/#/unknown-view"
    script = script.replace("ROUTES", json.dumps([*routes, unknown]))
    views = _run_jsdom_script(tmp_path, "plugin_deeplinks", script)
    for route in routes:
        tab = route.removeprefix("/#/").split("/")[0].split("?")[0]
        assert views[route] == [f"tab-{tab}"], route
    assert views[unknown] == views[routes[-1]]


def test_rec146_static_hygiene_and_zero_inline_handlers() -> None:
    node_bin = shutil.which("node")
    assert node_bin, "node binary required for JS syntax checks"

    for js_file in sorted(_ASSETS_DIR.glob("*.js")):
        chk = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True, timeout=10.0)
        assert chk.returncode == 0, f"Syntax error in {js_file.name}: {chk.stderr}"

    inline_re = re.compile(r"\bon(?:click|change|input|keydown)\s*=", re.IGNORECASE)

    # Zero inline DOM event handlers in today.js and vault.js
    today_src = _TODAY_JS.read_text(encoding="utf-8")
    vault_src = _VAULT_JS.read_text(encoding="utf-8")
    assert not inline_re.search(today_src), "today.js must not contain inline onclick/onchange/oninput/onkeydown"
    assert not inline_re.search(vault_src), "vault.js must not contain inline onclick/onchange/oninput/onkeydown"

    # REC-365 retires the global palette, including dormant entry points.
    html_src = _HTML_PATH.read_text(encoding="utf-8")
    aside_match = re.search(r"<aside\b[^>]*>[\s\S]*?</aside>", html_src)
    assert aside_match is not None, "Missing <aside class='sidebar'> in index.html"
    aside_html = aside_match.group(0)
    assert "cmdkBtn" not in html_src and "cmdkModal" not in html_src
    assert "open-cmdk" not in today_src + _CORE_JS.read_text(encoding="utf-8")
    assert 'class="sb-cmdk"' not in aside_html
    assert not inline_re.search(aside_html), "Sidebar header in index.html must use delegated events, not inline onclick"

    # renderSidebar() in core.js must use delegated events only
    core_src = _CORE_JS.read_text(encoding="utf-8")
    rs_match = re.search(r"function renderSidebar\(\) \{[\s\S]*?\n\}", core_src)
    assert rs_match is not None, "Missing renderSidebar() in core.js"
    assert not inline_re.search(rs_match.group(0)), "renderSidebar() must not emit inline onclick/onchange handlers"

    # Guardrails in workbench.css
    css_src = _CSS_PATH.read_text(encoding="utf-8")
    assert css_src.count("{") == css_src.count("}"), "Unbalanced CSS braces in workbench.css"
    assert ".hidden { display: none !important; }" in css_src
    assert "body.native-macos .ma-topbar { padding-top: 22px; }" in css_src
    assert "padding-top: 44px;" in css_src and "-webkit-app-region: drag;" in css_src
    assert not re.search(
        r"https?://(?:fonts\.googleapis|fonts\.gstatic|cdn\.|unpkg\.com|cdn\.jsdelivr|cdnjs\.cloudflare|esm\.sh)",
        css_src,
        flags=re.IGNORECASE,
    ), "External CDN / webfont URLs are forbidden"


def test_rec146_quiet_sidebar_more_disclosure_and_projects_jsdom(tmp_path: Path) -> None:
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
    win.__atlasCalls = [];
    win.__commandCalls = 0;
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.navigator.clipboard = { writeText: async () => {} };
    win.fetch = async (url) => {
      if (String(url).startsWith('/api/command/search')) win.__commandCalls++;
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: { returned: 42, memories_active: 18 } });
      if (u.startsWith('/api/v2/md-memory/index')) return { ok: true, status: 200, json: async () => ({ enabled: false }) };
      if (u.startsWith('/api/memory/atlas')) {
        win.__atlasCalls.push(u);
        return ok({
          memories: [],
          decisions: [],
          summary: { active_memories: 18, active_decisions: 4 },
          user_profile: {},
          project_profiles: {
            'alpha-core': { summary: 'Alpha Core' },
            'beta-docs': { summary: 'Beta Docs' },
          },
        });
      }
      if (u.startsWith('/api/channels/status')) {
        return ok({
          channels: [
            { source: 'browser', label: '浏览器', counts: { total: 89927 }, is_plugin: false, category: 'core' },
            { source: 'ai_chat', label: 'AI 对话', counts: { total: 4210 }, is_plugin: false, category: 'core' },
            { source: 'clipboard', label: '剪贴板', counts: { total: 315 }, is_plugin: false, category: 'core' },
            { source: 'notes.sample', label: '本地笔记', counts: { total: 120 }, is_plugin: true, icon: 'plug', daemon_status: { running: true } },
            { source: 'vault', label: '加密资料库', counts: { total: 5 }, is_plugin: false, category: 'vault' },
          ],
          im_sessions: [],
          doctors: { browser: { readable_profiles: 2 } },
        });
      }
      if (u.startsWith('/api/agents/status')) return ok({ clients: [], connected_count: 2, installed_count: 3 });
      if (u.startsWith('/api/plugins')) return ok({ plugins: [{ id: 'notes.sample' }] });
      if (u.startsWith('/api/vault/status')) return ok({ initialized: true, unlocked: false, pending_requests: [], pending_requests_count: 0 });
      if (u.startsWith('/api/debug/overview')) {
        return ok({
          projects: [
            { project: 'alpha-core', event_count: 140 },
            { project: 'beta-docs', event_count: 32 },
            { project: 'unassigned', event_count: 19 },
          ],
        });
      }
      if (u.startsWith('/api/v1/feed/memory-diffs')) return ok({ batches: [] });
      if (u.startsWith('/api/v1/dream/config')) return ok({ config: { enabled: true }, scheduler: {}, runners: { has_automated_runner: true, active_runner: 'local-cli', runners: [] } });
      if (u.startsWith('/api/v1/dream/runs')) return ok({ runs: [] });
      return ok({});
    };
  },
});

setTimeout(async () => {
  const w = dom.window;
  const doc = w.document;
  w.renderSidebar();

  const primaryBtns = Array.from(doc.querySelectorAll('.sb-primary > .sb-item[data-tab]'));
  const primaryTabs = primaryBtns.map((b) => b.dataset.tab);
  const primaryLabels = primaryBtns.map((b) => b.querySelector('.sb-name')?.textContent?.trim() || '');
  const cntBadges = doc.querySelectorAll('#sidebarNav .sb-cnt').length;
  const greenDots = doc.querySelectorAll('#sidebarNav .sb-dot').length;

  // Neither desktop shortcut may consume the key or request global results.
  const shortcutsFree = [{metaKey:true}, {ctrlKey:true}].every(mod =>
    doc.dispatchEvent(new w.KeyboardEvent("keydown", {key:"k", bubbles:true, cancelable:true, ...mod})));
  const globalSearchGone = !doc.querySelector('#cmdkBtn,#cmdkModal,#cmdkInput,[data-sb-action="open-cmdk"]')
    && typeof w.openCmdK === 'undefined';
  // No redundant "More" disclosure: 数据源 is primary nav and 项目档案 lives on the 项目 section header
  const hasMoreBtn = Boolean(doc.querySelector('.sb-more-btn'));
  const noSidebarProjects = !doc.querySelector('#sidebar #projectSel, #sidebar .sb-proj-section');
  w.switchTab("memory");
  await new Promise(r => setTimeout(r, 100));
  const projArchiveBtn = doc.querySelector('#tab-memory [data-ma-action="project-profiles"]');
  const projArchiveLabel = projArchiveBtn?.textContent?.trim() || '';
  projArchiveBtn?.click();
  const tabAfterArchive = w.eval('STATE').tab;
  w.switchTab('warehouse');
  const warehousePrimaryActive = Boolean(doc.querySelector('.sb-primary > .sb-item[data-tab="warehouse"]')?.classList.contains('on'));

  w.switchTab("memory");
  await new Promise(r => setTimeout(r, 100));
  const picker = () => doc.querySelector('#tab-memory #projectSel');
  const projItems = Array.from(picker().options).slice(1).map(o => o.value);
  function pick(name) {
    picker().value=name;
    picker().dispatchEvent(new w.Event('change', {bubbles:true}));
  }
  pick('alpha-core');
  await new Promise(r => setTimeout(r, 80));
  const stateObj = w.eval('STATE');
  const projSelected = stateObj.project;
  const tabAfterProj = stateObj.tab;
  const selectedValue = picker().value;
  const scopeVisible = doc.querySelector('.sb-primary [data-tab="memory"]').textContent.includes('alpha-core');
  pick('');
  const projCleared = stateObj.project;
  doc.querySelector('#sidebarFoot [data-sb-action="open-settings"]').click();
  const controlsInSettings = !!doc.querySelector('[data-settings-action="check-update"]')
    && !!doc.querySelector('[data-settings-action="open-feedback"]');
  const footText = doc.getElementById('sidebarFoot')?.textContent || '';

  console.log(JSON.stringify({
    errs: w.__errs,
    primaryTabs,
    primaryLabels,
    cntBadges,
    greenDots,
    shortcutsFree, globalSearchGone, commandCalls:w.__commandCalls,
    hasMoreBtn,
    projArchiveLabel,
    tabAfterArchive,
    warehousePrimaryActive,
    projItems,
    projSelected,
    tabAfterProj,
    noSidebarProjects, selectedValue, scopeVisible, controlsInSettings,
    projCleared,
    footHasEngineReady: footText.includes('本地引擎就绪'),
    footHasFeedback: footText.includes('反馈'),
    footHasSettings: footText.includes('设置'),
    footHasDebug: footText.includes('调试'),
    atlasFilteredCall: w.__atlasCalls.some((u) => u.includes('project=alpha-core')),
  }));
  process.exit(0);
}, 260);
"""
    out = _run_jsdom_script(tmp_path, "sidebar", script)
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"
    assert out["primaryTabs"] == ["today", "todos", "knowledge", "memory", "warehouse", "agents", "vault"]
    assert out["primaryLabels"] == ["今天", "事项", "知识", "记忆全景", "数据源", "接入 Agent", "加密资料库"]
    assert out["cntBadges"] == 0, "Sidebar must not display noisy numeric counter badges"
    assert out["greenDots"] == 0, "Sidebar must not display noisy green indicator dots"
    assert out["shortcutsFree"] is True and out["globalSearchGone"] is True
    assert out["commandCalls"] == 0
    assert out["hasMoreBtn"] is False
    assert "档案" in out["projArchiveLabel"]
    assert out["tabAfterArchive"] == "profiles"
    assert out["warehousePrimaryActive"] is True
    assert out["projItems"] == ["alpha-core", "beta-docs"]
    assert out["projSelected"] == "alpha-core"
    assert out["tabAfterProj"] == "memory"
    assert out["selectedValue"] == "alpha-core" and out["scopeVisible"]
    assert out["noSidebarProjects"] and out["controlsInSettings"]
    assert out["projCleared"] == ""
    assert out["footHasEngineReady"] is False
    assert out["footHasFeedback"] is False
    assert out["footHasSettings"] is True
    assert out["footHasDebug"] is False, "Debug entry belongs inside Settings modal, not the sidebar footer"
    assert out["atlasFilteredCall"] is True


def test_rec146_today_single_layer_and_m3_button_hierarchy_jsdom(tmp_path: Path) -> None:
    """Plan A+ Homepage: unified topbar, independent editorial feed cards, 2 single-layer right-rail cards, and delegated interactions."""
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
    win.__xssTriggered = false;
    win.__copied = [];
    win.__posts = [];
    win.localStorage.setItem('rawmemory_quickstart_dismissed_v1', '1');
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.navigator.clipboard = { writeText: async (t) => { win.__copied.push(String(t)); } };
    const diffCreatedAt = Date.now() - 120000;
    win.fetch = async (url, init) => {
      const u = String(url);
      const method = (init && init.method) ? String(init.method).toUpperCase() : 'GET';
      const body = (init && init.body) ? JSON.parse(String(init.body)) : null;
      if (method === 'POST') win.__posts.push({ url: u, body });
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });

      if (u.startsWith('/api/v1/today/pulse')) {
        return ok({
          recall: {
            total_recalls: 461,
            used_this_week: 16,
            used_this_week_memories: 16,
            new_this_week_memories: 14,
            active_memories: 27,
            memories_count: 23,
            decisions_count: 4,
            top_memory: {
              id: 'mem_top',
              title: '偏好深色极简界面',
              kind: 'preference',
              usage_count: 48,
              last_used_at: Date.now() - 3600000,
            },
          },
          rhythm: {
            streak_days: 212,
            days: [
              { day_key: '2026-12-01', label: '二', count: 40, level: 2, is_today: false },
              { day_key: '2026-12-02', label: '三', count: 95, level: 4, is_today: false },
              { day_key: '2026-12-03', label: '四', count: 120, level: 5, is_today: false },
              { day_key: '2026-12-04', label: '五', count: 70, level: 3, is_today: false },
              { day_key: '2026-12-05', label: '六', count: 30, level: 1, is_today: false },
              { day_key: '2026-12-06', label: '日', count: 80, level: 3, is_today: false },
              { day_key: '2026-12-07', label: '今', count: 90, level: 4, is_today: true },
            ],
            links_total: 102866,
            active_sources_count: 8,
          },
          echoes: [],
          recent_memories: [],
          recent_feed: [
            {
              id: 'mem_r1',
              target_type: 'decision',
              kind: 'decision',
              title: 'local_first_storage_decision',
              body: '所有原始记录留在本地数据库，不经云端中转。',
              privacy: 'shareable',
              verified: true,
              project: 'alpha-core',
              primary_source: 'ai_chat',
              usage_count: 5,
              last_used_at: Date.now() - 1800000,
              created_at: Date.now() - 3600000,
              updated_at: Date.now() - 3600000,
              evidence_count: 3,
            },
            {
              id: 'mem_r2',
              target_type: 'memory',
              kind: 'preference',
              title: 'XSS Guard <img src=x onerror="window.__xssTriggered=true">',
              body: '优先复用单层表面与克制中性灰阶。',
              privacy: 'local_only',
              verified: true,
              project: null,
              primary_source: 'browser',
              usage_count: 7,
              last_used_at: Date.now() - 7200000,
              created_at: Date.now() - 7200000,
              updated_at: Date.now() - 7200000,
              evidence_count: 2,
            },
          ],
          recent_recalls: [
            {
              source: 'remote_mcp',
              agent: 'Antigravity',
              tool: 'recall_memory',
              count: 3,
              ts_ms: Date.now() - 720000,
            },
            {
              source: 'local',
              agent: '',
              memory_id: 'mem_r1',
              target_type: 'decision',
              kind: 'decision',
              title: 'local_first_storage_decision',
              body: '所有原始记录留在本地数据库，不经云端中转。',
              usage_count: 5,
              ts_ms: Date.now() - 3600000,
            },
          ],
        });
      }
      if (u.startsWith('/api/timeline/memory/annotate')) {
        return ok({ ok: true, id: body?.target_id || 'mem_d1' });
      }
      if (u.startsWith('/api/timeline/memory/restore')) {
        return ok({ ok: true });
      }
      if (u.startsWith('/api/timeline/memory')) {
        return ok({ items: [], summary: { returned: 0, memories_active: 27, today_day_key: '2026-12-07' } });
      }
      if (u.startsWith('/api/v1/feed/memory-diffs/ack')) {
        if (body && body.reset) {
          win.__ackThrough = Number(body.previous_through_ms || 0);
          win.__ackIds = Array.isArray(body.previous_ids) ? body.previous_ids : [];
          return ok({ ok: true, acknowledged_through_ms: win.__ackThrough, acknowledged_ids: win.__ackIds, previous_through_ms: 0, previous_ids: [] });
        }
        const prevT = Number(win.__ackThrough || 0);
        const prevI = Array.isArray(win.__ackIds) ? win.__ackIds.slice() : [];
        if (Array.isArray(body && body.ids) && body.ids.length) {
          win.__ackIds = Array.from(new Set([...prevI, ...body.ids]));
        } else {
          win.__ackThrough = Number((body && body.through_ms) || Date.now());
        }
        return ok({ ok: true, acknowledged_through_ms: win.__ackThrough || 0, acknowledged_ids: win.__ackIds || [], previous_through_ms: prevT, previous_ids: prevI });
      }
      if (u.startsWith('/api/v1/feed/memory-diffs/') && u.endsWith('/annotate')) {
        return ok({ ok: true, id: 'diff_add', user_annotation: body?.annotation || '' });
      }
      if (u.startsWith('/api/v1/feed/memory-diffs/') && u.endsWith('/revert')) {
        return ok({ ok: true, id: 'diff_add', reverted: true });
      }
      if (u.startsWith('/api/v1/feed/memory-diffs')) {
        const ackThrough = Number(win.__ackThrough || 0);
        const ackIds = new Set(Array.isArray(win.__ackIds) ? win.__ackIds : []);
        const reviewedAdd = ackIds.has('diff_add') || (ackThrough > 0 && diffCreatedAt <= ackThrough);
        return ok({
          acknowledged_through_ms: ackThrough,
          acknowledged_ids: Array.from(ackIds),
          unread_count: reviewedAdd ? 0 : 1,
          batches: [
            {
              dream_run_key: 'run_20261207',
              created_at: diffCreatedAt,
              items: [
                {
                  id: 'diff_add',
                  memory_id: 'mem_d1',
                  target_id: 'mem_d1',
                  target_kind: 'memory',
                  memory_kind: 'preference',
                  change_type: 'added',
                  title: '优先使用单层卡片与克制中性灰阶',
                  summary: '避免嵌套边框与视觉噪音。',
                  body: '每屏保持克制的按钮层级与单层中性灰边界，减少阅读负担。',
                  privacy: 'shareable',
                  project: 'alpha-core',
                  primary_source: 'ai_chat',
                  created_at: diffCreatedAt,
                  reviewed: reviewedAdd,
                  evidence_count: 3,
                  usage_count: 4,
                  evidence_previews: [{ source: 'ai_chat', snippet: '减少视觉噪音' }],
                },
                {
                  id: 'diff_dec',
                  change_type: 'decayed',
                  title: '旧规则降权',
                  summary: '30 天未命中',
                  created_at: diffCreatedAt,
                  reviewed: false,
                  evidence_previews: [],
                },
              ],
            },
          ],
        });
      }
      if (u.startsWith('/api/v1/dream/config')) {
        return ok({
          config: { enabled: true, auto_triage_noise: true, schedule_hour: 23, schedule_minute: 30, runner_mode: 'auto' },
          scheduler: { schedule_label: '23:30', launchagent_installed: true },
          runners: { has_automated_runner: true, active_runner: 'local-runner', recommended_runner: 'local-runner', runners: [] },
        });
      }
      if (u.startsWith('/api/v1/dream/lifecycle')) {
        return ok({
          summary: { procedural_candidates: 1 },
          expiring_soon: [],
          expired_or_decayed: [],
          conflicts: [],
          procedural_candidates: [
            { memory_id: 'mem_cand_1', title: '优先用表格对比多个方案', distinct_days: 4, usage_count: 9 },
          ],
          active_procedural: [],
        });
      }
      if (u.startsWith('/api/v1/dream/runs')) return ok({ runs: [] });
      if (u.startsWith('/api/v2/md-memory/index')) return { ok: true, status: 200, json: async () => ({ enabled: false }) };
      if (u.startsWith('/api/memory/atlas')) return ok({ memories: [], decisions: [], summary: {}, user_profile: {}, project_profiles: {} });
      if (u.startsWith('/api/channels/status')) return ok({ channels: [], im_sessions: [], doctors: {} });
      if (u.startsWith('/api/agents/status')) return ok({ clients: [{ id: 'antigravity', name: 'Antigravity', connected: true }], connected_count: 1, installed_count: 1 });
      if (u.startsWith('/api/plugins')) return ok({ plugins: [] });
      if (u.startsWith('/api/vault/status')) return ok({ initialized: true, unlocked: false, pending_requests: [{ id: 'vr_1' }], pending_requests_count: 1 });
      if (u.startsWith('/api/debug/overview')) return ok({ projects: [] });
      return ok({});
    };
  },
});

async function run() {
  const w = dom.window;
  const doc = w.document;
  await new Promise((r) => setTimeout(r, 320));
  const home = doc.getElementById('tab-today');
  if (home.querySelector('.hb-fcard') || !home.querySelector('#hb-day-plan')) throw Error('Today should show the agenda');

  // 1. Unified single-line Topbar + removed legacy chrome (ZERO .hb-omni, ZERO #hb-pillars-host, ZERO .hb-card--echo)
  const pageTitle = home.querySelector('.hb-page-title')?.textContent?.trim() || '';
  const dateTxt = home.querySelector('.hb-page-date')?.textContent?.trim() || '';
  const schedPillTxt = home.querySelector('.hb-sched-pill')?.textContent?.trim() || '';
  const hasOmni = Boolean(home.querySelector('.hb-omni') || doc.getElementById('hbOmniInput'));
  const hasPillarsHost = Boolean(doc.getElementById('hb-pillars-host'));
  const hasEchoCard = Boolean(home.querySelector('.hb-card--echo') || home.textContent.includes('记忆回响'));
  const inlineHandlerCount = home.querySelectorAll('[onclick],[onchange],[oninput],[onkeydown]').length;
  const filledAtRest = Array.from(home.querySelectorAll('.md-btn--filled')).map((b) => b.textContent.trim());

  // 2. Schedule shortcut -> a separate settings page with the existing commands
  const drawerInitiallyClosed = !home.querySelector('.dc-drawer');
  home.querySelector('.hb-sched-pill')?.click();
  const detail = doc.getElementById('tab-organize');
  const drawerOpened = w.location.hash === '#organize' && !detail.classList.contains('hidden')
    && Boolean(detail.querySelector('.dc-drawer')) && !home.querySelector('.dc-drawer');
  const drawerHasLifecycleToggle = Boolean(detail.querySelector('.dc-drawer .dc-lc-toggle'));
  const runNowBtn = detail.querySelector('[data-dc-action="run-now"]');
  const runNowIsTonal = Boolean(runNowBtn?.classList.contains('md-btn--tonal'));
  const runNowIsFilled = Boolean(runNowBtn?.classList.contains('md-btn--filled'));
  detail.querySelector('#dream-back').click();
  const drawerClosedAgain = w.location.hash === '#today' && !home.querySelector('.dc-drawer')
    && detail.classList.contains('hidden') && doc.activeElement === home.querySelector('.hb-sched-pill');

  // 3. Independent .hb-fcard feed cards & Right Sticky Rail (strictly 2 single-layer cards)
  const railCardCount = home.querySelectorAll('.hb-rail-col .hb-rail-card').length;
  const recallHero = home.querySelector('.hb-kpi-num')?.textContent?.trim() || '';
  const recallSub = home.querySelector('.hb-kpi-sub')?.textContent?.trim() || '';
  const rhythmColCount = home.querySelectorAll('.hb-rhythm-col').length;
  const lastRhythmLabel = Array.from(home.querySelectorAll('.hb-rhythm-lbl')).pop()?.textContent?.trim() || '';
  const railHasVaultAction = home.querySelector('#hb-rail-host')?.textContent?.includes('1 条资料库授权待确认') || false;
  const recallLogCount = home.querySelectorAll('.hb-log-row').length;

  w.switchTab('memory-review');
  const tab = doc.getElementById('tab-memory-review');
  const segLabels = Array.from(tab.querySelectorAll('.hb-filter-seg .md-seg-btn')).map((b) => b.textContent.replace(/\s+/g, ' ').trim());
  const ackBtnTxt = tab.querySelector('[data-home-action="ack-all-diffs"]')?.textContent?.trim() || '';
  const pendingCardCount = tab.querySelectorAll('.hb-fcard').length;
  const firstCardBody = tab.querySelector('.hb-fcard .hb-fcard-body')?.textContent?.trim() || '';
  // 4. Filter switching: 近期全部 -> verifies snake_case title humanization & local_only privacy label
  tab.querySelector('[data-home-action="set-filter"][data-filter="all"]')?.click();
  const allCardsCount = tab.querySelectorAll('.hb-fcard').length;
  const allFeedText = tab.querySelector('#hb-feed-host')?.textContent || '';
  const leakedSnakeCase = allFeedText.includes('local_first_storage_decision');
  const leakedRawPrivacy = allFeedText.includes('local_only') || allFeedText.includes('shareable');
  tab.querySelector('[data-home-action="set-filter"][data-filter="decision"]')?.click();
  const decCardsCount = tab.querySelectorAll('.hb-fcard').length;
  tab.querySelector('[data-home-action="set-filter"][data-filter="pending"]')?.click();

  // 5. Card ⋯ pop-menu + privacy toggle + inline 改一句 editor (sole Filled '保存' ONLY inside active edit)
  tab.querySelector('.hb-fcard[data-row-key="diff:diff_add"] [data-home-action="toggle-card-menu"]')?.click();
  const menuOpen = Boolean(tab.querySelector('.hb-card-pop'));
  const menuItems = Array.from(tab.querySelectorAll('.hb-card-pop .pop-item')).map((b) => b.textContent.trim());
  tab.querySelector('.hb-card-pop [data-home-action="toggle-row-privacy"]')?.click();
  await new Promise((r) => setTimeout(r, 80));
  const privacyPost = w.__posts.find((p) => p.url === '/api/timeline/memory/annotate' && p.body?.privacy_tier === 'local_only');

  tab.querySelector('.hb-fcard[data-row-key="diff:diff_add"] [data-home-action="start-edit"]')?.click();
  const filledWhileEditing = Array.from(tab.querySelectorAll('.md-btn--filled')).map((b) => b.textContent.trim());
  const editInp = tab.querySelector('[data-home-edit-key="diff:diff_add"]');
  editInp.value = '已确认，长期生效';
  editInp.dispatchEvent(new w.Event('input', { bubbles: true }));
  editInp.dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
  await new Promise((r) => setTimeout(r, 80));
  const annotatePost = w.__posts.find((p) => p.url.includes('/api/v1/feed/memory-diffs/diff_add/annotate'));

  // 6. Click '全部没问题 ✓' -> Inbox Zero + 撤销 + 查看最近已看
  tab.querySelector('[data-home-action="ack-all-diffs"]')?.click();
  await new Promise((r) => setTimeout(r, 80));
  const ackPost = w.__posts.find((p) => p.url === '/api/v1/feed/memory-diffs/ack' && !(p.body && p.body.reset));
  const zeroStateVisible = Boolean(tab.querySelector('[data-inbox-state="zero"]'));
  const zeroStateText = tab.querySelector('[data-inbox-state="zero"]')?.textContent?.trim() || '';
  tab.querySelector('[data-home-action="toggle-reviewed-peek"]')?.click();
  const reviewedPeekCount = tab.querySelectorAll('.hb-reviewed-stack .hb-fcard').length;

  // Click '撤销' -> restores pending card
  tab.querySelector('[data-home-action="undo-ack-diffs"]')?.click();
  await new Promise((r) => setTimeout(r, 80));
  const undoAckPost = w.__posts.find((p) => p.url === '/api/v1/feed/memory-diffs/ack' && p.body && p.body.reset === true);
  const restoredUnreadCount = tab.querySelectorAll('.hb-feed-list .hb-fcard').length;

  // 7. REC-260: Forget row directly from outermost .hb-fcard-acts (no longer buried in ⋯ menu) -> revert POST
  const outerForgetBtn = tab.querySelector('.hb-fcard[data-row-key="diff:diff_add"] .hb-fcard-acts [data-home-action="forget-row"]');
  outerForgetBtn?.click();
  await new Promise((r) => setTimeout(r, 80));
  const revertPost = w.__posts.find((p) => p.url.includes('/api/v1/feed/memory-diffs/diff_add/revert'));

  // 8. Click '全景 →' -> jumps to memory tab
  tab.querySelector('[data-home-action="open-all-memories"]')?.click();
  const tabAfterJump = w.eval('STATE').tab;

  console.log(JSON.stringify({
    errs: w.__errs,
    xssTriggered: w.__xssTriggered,
    pageTitle,
    dateTxt,
    segLabels,
    schedPillTxt,
    ackBtnTxt,
    hasOmni,
    hasPillarsHost,
    hasEchoCard,
    inlineHandlerCount,
    filledAtRest,
    drawerInitiallyClosed,
    drawerOpened,
    drawerHasLifecycleToggle,
    runNowIsTonal,
    runNowIsFilled,
    drawerClosedAgain,
    pendingCardCount,
    firstCardBody,
    railCardCount,
    recallHero,
    recallSub,
    rhythmColCount,
    lastRhythmLabel,
    railHasVaultAction,
    recallLogCount,
    allCardsCount,
    leakedSnakeCase,
    leakedRawPrivacy,
    decCardsCount,
    menuOpen,
    menuItems,
    privacyPostCalled: Boolean(privacyPost),
    filledWhileEditing,
    annotateNote: annotatePost?.body?.annotation || '',
    ackCalled: Boolean(ackPost),
    zeroStateVisible,
    zeroStateText,
    reviewedPeekCount,
    undoAckCalled: Boolean(undoAckPost),
    restoredUnreadCount,
    revertCalled: Boolean(revertPost),
    tabAfterJump,
  }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom_script(tmp_path, "today", script)
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"
    assert out["xssTriggered"] is False
    assert out["pageTitle"] == "今天"
    assert not re.search(r"\b20\d{2}\b", out["dateTxt"]), f"Date banner should omit year: {out['dateTxt']}"
    assert out["segLabels"] == ["待确认 1", "近期全部", "偏好", "决策"]
    assert "23:30 自动整理" in out["schedPillTxt"]
    assert out["ackBtnTxt"] == "全部没问题 ✓"
    assert out["hasOmni"] is False, "Plan A+ must remove legacy middle omni input bar"
    assert out["hasPillarsHost"] is False, "Plan A+ must remove redundant 3-pillar tabs on Today"
    assert out["hasEchoCard"] is False, "Plan A+ must remove 记忆回响 flashcard"
    assert out["inlineHandlerCount"] == 0, "Zero inline on* handlers allowed on Today"
    assert out["filledAtRest"] == [], f"Expected zero Filled buttons at rest on Today, got {out['filledAtRest']}"
    assert out["drawerInitiallyClosed"] is True
    assert out["drawerOpened"] is True
    assert out["drawerHasLifecycleToggle"] is True
    assert out["runNowIsTonal"] is True and out["runNowIsFilled"] is False
    assert out["drawerClosedAgain"] is True
    assert out["pendingCardCount"] == 1
    assert "单层中性灰边界" in out["firstCardBody"]
    assert out["railCardCount"] == 2, f"Expected strictly 2 single-layer right-rail cards, got {out['railCardCount']}"
    assert out["recallHero"] == "461"
    assert "27 条生效" in out["recallSub"] and "连续 212 天" in out["recallSub"]
    assert out["rhythmColCount"] == 7 and out["lastRhythmLabel"] == "今"
    assert out["railHasVaultAction"] is True
    assert out["recallLogCount"] == 2
    assert out["allCardsCount"] == 3
    assert out["leakedSnakeCase"] is False, "snake_case title must be humanized on Today feed cards"
    assert out["leakedRawPrivacy"] is False, "Raw privacy enum must not leak on Today feed cards"
    assert out["decCardsCount"] == 1
    assert out["menuOpen"] is True
    assert out["menuItems"] == ["在记忆全景查看"]
    assert out["privacyPostCalled"] is False
    assert out["filledWhileEditing"] == ["保存"]
    assert out["annotateNote"] == "已确认，长期生效"
    assert out["ackCalled"] is True
    assert out["zeroStateVisible"] is True
    assert "近期新记忆都看过啦" in out["zeroStateText"]
    assert out["reviewedPeekCount"] >= 1
    assert out["undoAckCalled"] is True
    assert out["restoredUnreadCount"] == 1
    assert out["revertCalled"] is True
    assert out["tabAfterJump"] == "memory"


def test_rec255_to_rec260_workbench_ui_polish_jsdom(tmp_path: Path) -> None:
    """End-to-end JSDOM + CSS regressions for REC-255, REC-256, REC-257, REC-258, REC-259, and REC-260."""
    css_src = _CSS_PATH.read_text(encoding="utf-8")

    # REC-257 CSS guard: high-contrast accent selected state on .kind-flt.on
    kind_flt_on = re.search(r"\.kind-flt\.on\s*\{([^}]*)\}", css_src)
    assert kind_flt_on and "var(--accent)" in kind_flt_on.group(1)

    # REC-258 CSS guard: .chub-tok-pill.is-heavy must NOT use amber warning color
    tok_heavy = re.search(r"\.chub-tok-pill\.is-heavy\s*\{([^}]*)\}", css_src)
    assert tok_heavy and "--md-sys-color-warn" not in tok_heavy.group(1)

    # REC-256 CSS guard: .mv2-split stretches equal-height framed panels (no half-screen void)
    mv2_split = re.search(r"\.mv2-split\s*\{([^}]*)\}", css_src)
    assert mv2_split and "align-items: stretch" in mv2_split.group(1)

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
    win.HTMLElement.prototype.scrollIntoView = function () {};
    const now = Date.now();
    win.fetch = async (url) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/v1/today/pulse')) {
        return ok({
          recall: { total_recalls: 10, active_memories: 2, used_this_week_memories: 1, new_this_week_memories: 1 },
          rhythm: { streak_days: 3, days: [], links_total: 10, active_sources_count: 2 },
          echoes: [],
          recent_memories: [],
          recent_feed: [
            {
              id: 'mem_md_1',
              target_type: 'memory',
              kind: 'preference',
              title: '偏好先审校文档结构',
              body: '修改前先读 [cgo/SOUL.md](file:///Users/demo/Context 补全计划/cgo/SOUL.md) 再动手。',
              privacy: 'shareable',
              verified: true,
              project: 'raw-memory',
              primary_source: 'ai_chat',
              usage_count: 2,
              created_at: now - 3600000,
              updated_at: now - 1800000,
              evidence_count: 4,
            },
          ],
        });
      }
      if (u.startsWith('/api/memory/provenance/mem_md_1')) {
        const longText = '请先检查 [cgo/SOUL.md](file:///Users/demo/Context 补全计划/cgo/SOUL.md) 与 [设计文档](https://example.com/docs/very/long/path/with/many/segments?token=abc) 里的核心原则，确保不要裸露冗长本地路径或破坏阅读排版。' + '补充说明内容。'.repeat(20);
        return ok({
          target_kind: 'memory',
          target_id: 'mem_md_1',
          evidence_total: 4,
          evidence_groups: [
            {
              episode_id: 'ep_md_1',
              title: '工作流复盘',
              primary_source: 'ai_chat',
              primary_source_label: 'AI 对话',
              events: [
                { raw_id: 'r1', source: 'ai_chat', source_label: 'AI 对话', actor: 'user', t_start: now - 4000000, body_preview: '帮我看一下 [cgo/SOUL.md](file:///Users/demo/Context 补全计划/cgo/SOUL.md)' },
                { raw_id: 'r2', source: 'ai_chat', source_label: 'AI 对话', actor: 'antigravity', t_start: now - 3900000, body_preview: longText },
                { raw_id: 'r3', source: 'ai_chat', source_label: 'AI 对话', actor: 'codex', t_start: now - 3800000, body_preview: '已同步检查 file:///Users/demo/Context/notes.md' },
                { raw_id: 'r4', source: 'ai_chat', source_label: 'AI 对话', actor: 'claude_code', t_start: now - 3700000, body_preview: '第四条原话确认完成。' },
              ],
            },
          ],
        });
      }
      if (u.startsWith('/api/v2/md-memory/index')) return { ok: true, status: 200, json: async () => ({ enabled: false }) };
      if (u.startsWith('/api/memory/atlas')) {
        return ok({
          summary: { active_total: 2, memories_count: 2, decisions_count: 0, global_count: 2, project_count: 0, ephemeral_count: 0, dormant_count: 0, archived_count: 0 },
          user_profile: { needs_review: false, traits: [] },
          project_profiles: {
            rfa: { display_name: 'Record for Agent', needs_review: true, summary: 'test' },
          },
          proposal_review: { ids: ['mem_prop_1'], count: 9 },
          memories: [
            {
              id: 'mem_md_1',
              title: '偏好先审校文档结构',
              body: '请参考 [cgo/SOUL.md](file:///Users/demo/Context 补全计划/cgo/SOUL.md) 保持结构清晰。',
              kind: 'preference',
              scope: 'global',
              privacy_tier: 'shareable',
              updated_at: now - 1800000,
              created_at: now - 3600000,
            },
          ],
          decisions: [],
        });
      }
      if (u.startsWith('/api/v1/feed/memory-diffs')) return ok({ batches: [] });
      if (u.startsWith('/api/v1/dream/config')) return ok({ config: { enabled: true }, scheduler: {}, runners: {} });
      if (u.startsWith('/api/v1/dream/runs')) return ok({ runs: [] });
      if (u.startsWith('/api/v2/context/health')) return ok({ sources: [] });
      if (u.startsWith('/api/v1/connect-hub/overview')) {
        return ok({
          local: {
            paused: false,
            detected_count: 2,
            total_startup_tokens: 12500,
            legacy_4layer_count: 1,
            clients: [
              { id: 'antigravity', name: 'Antigravity', vendor: 'Google', installed: true, connected: true, up_to_date: false, needs_upgrade: true, channel_mode: 'legacy_4layer', token_bill: { startup_tokens: 8100, is_legacy_4layer: true, target_slim_tokens: 50 }, desc: 'Long repetitive boilerplate' },
              { id: 'codex', name: 'Codex', vendor: 'OpenAI', installed: true, connected: true, up_to_date: true, needs_upgrade: false, channel_mode: 'cli', token_bill: { startup_tokens: 50, is_legacy_4layer: false }, desc: 'Long repetitive boilerplate' },
            ],
          },
          remote: { running: false, active_grants_count: 0 },
        });
      }
      if (u.startsWith('/api/agents/status')) {
        return ok({
          connected_count: 2,
          installed_count: 2,
          paused: false,
          visibility: { decisions_shareable: 29, memories_shareable: 42, raw_shareable: 2000, raw_local_only: 100 },
          dream_status: { due: true, new_episodes: 25, reasons: ['25 new episodes'] },
          clients: [
            { id: 'antigravity', name: 'Antigravity', vendor: 'Google', installed: true, connected: true, up_to_date: false, needs_upgrade: true, channel_mode: 'legacy_4layer', token_bill: { startup_tokens: 8100, is_legacy_4layer: true, target_slim_tokens: 50 }, desc: 'Long repetitive boilerplate' },
            { id: 'codex', name: 'Codex', vendor: 'OpenAI', installed: true, connected: true, up_to_date: true, needs_upgrade: false, channel_mode: 'cli', token_bill: { startup_tokens: 50, is_legacy_4layer: false }, desc: 'Long repetitive boilerplate' },
          ],
          tools: [],
        });
      }
      if (u.startsWith('/api/plugins')) {
        return ok({
          registries: [],
          plugins: [
            { id: 'p_notes', name: 'Notes Sync', author: 'Community', version: '1.0.0', installed: true, enabled: true, source_namespace: 'notes.sample', category: 'notes', description: 'Notes connector' },
            { id: 'p_im', name: 'Chat Connector', author: 'Community', version: '1.0.0', installed: true, enabled: true, source_namespace: 'im.sample', category: 'im', description: 'IM connector' },
          ],
        });
      }
      if (u.startsWith('/api/channels/status')) {
        return ok({
          channels: [
            { source: 'browser', label: '浏览器', kind: 'first_party', counts: { total: 10 } },
            { source: 'ai_chat', label: 'AI 对话', kind: 'first_party', counts: { total: 20 } },
          ],
        });
      }
      if (u.startsWith('/api/summary')) return ok({ counts: {}, projects: [], engine: { ok: true } });
      return ok({});
    };
  },
});

async function run() {
  const w = dom.window;
  const doc = w.document;
  await new Promise((r) => setTimeout(r, 260));

  // 1. REC-259 & REC-260 on Today tab
  w.switchTab('memory-review');
  const todayTab = doc.getElementById('tab-memory-review');
  const railStatusText = doc.getElementById('tab-today').querySelector('[data-rail-card="status"]')?.textContent || '';
  const rec259NoRedundantCopy = !railStatusText.includes('私密记录仅留本机');
  const outerForget = todayTab.querySelector('.hb-fcard .hb-fcard-acts [data-home-action="forget-row"]');
  const rec260OuterForgetVisible = Boolean(outerForget && outerForget.textContent.trim().length > 0);
  todayTab.querySelector('.hb-fcard [data-home-action="toggle-card-menu"]')?.click();
  const rec260NoDupInMenu = !todayTab.querySelector('.hb-card-pop [data-home-action="forget-row"]');

  // 2. REC-255 on Today provenance drawer + Memory Atlas markdown cleaner
  todayTab.querySelector('.hb-fcard [data-home-action="toggle-card-provenance"]')?.click();
  await new Promise((r) => setTimeout(r, 140));
  const drawer = todayTab.querySelector('.hb-prov-drawer');
  const drawerText = drawer ? drawer.textContent : '';
  const rec255NoFileUrl = !drawerText.includes('file:///') && !drawerText.includes('](');
  const rec255KeepsLabel = drawerText.includes('cgo/SOUL.md');
  const rec255SpeakersFormatted = drawerText.includes('Antigravity') && drawerText.includes('Codex') && !/\bantigravity\b/.test(drawerText);
  const rec255SourceDeduped = Boolean(drawer?.querySelector('.hb-prov-ep-src')) && (drawerText.match(/AI 对话/g) || []).length === 1;
  const rec255HasSelfRole = Boolean(drawer?.querySelector('.hb-prov-quote.is-self'));
  const quotesBeforeAll = drawer ? drawer.querySelectorAll('.hb-prov-quote').length : 0;
  drawer?.querySelector('[data-home-action="toggle-prov-all"]')?.click();
  const quotesAfterAll = todayTab.querySelectorAll('.hb-prov-drawer .hb-prov-quote').length;
  const quoteExpandBtn = todayTab.querySelector('.hb-prov-drawer [data-home-action="toggle-prov-quote"]');
  quoteExpandBtn?.click();
  const rec255QuoteExpanded = Boolean(todayTab.querySelector('.hb-prov-drawer .hb-prov-quote-text.is-expanded'));
  const atlasCleanPlain = w._maCleanMarkdownPlain('看 [cgo/SOUL.md](file:///Users/demo/Context 补全计划/cgo/SOUL.md)');
  const atlasCleanHtml = w._maCleanMarkdownHtml('看 [cgo/SOUL.md](file:///Users/demo/Context 补全计划/cgo/SOUL.md)');

  // 2b. P0 XSS + P1 Markdown/URL cleaner + P1 Graph sublabel priority regressions
  const xssPayload = '[a](https://example.com/[x](file:///foo) ) [b](https://x.com/onmouseover=window.__XSS=1//)';
  const xssHost = doc.createElement('div');
  xssHost.innerHTML = w.renderSafeMarkdown(xssPayload);
  const xssHasOnAttr = Array.from(xssHost.querySelectorAll('*')).some((el) =>
    Array.from(el.attributes).some((a) => /^on/i.test(a.name))
  );
  const nestedCodeHtml = w.renderSafeMarkdown(
    '[`cgo/SOUL.md`](file:///Users/demo/cgo/SOUL.md) [a*b*c](file:///Users/demo/a*b*c) [see `SOUL.md` here](file:///Users/demo/SOUL.md) [see `foo.md` docs](https://example.com/docs)'
  );
  const bareFileMdHtml = w.renderSafeMarkdown(
    '请看 file:///tmp/demo/notes.txt，以及 file:///tmp/demo/spec.md. 与 file:///tmp/%3Cimg%20onerror=1%3E.txt'
  );
  const bareFileHost = doc.createElement('div');
  bareFileHost.innerHTML = bareFileMdHtml;
  const bareFileSafeAndClean =
    !bareFileMdHtml.includes('file://')
    && bareFileMdHtml.includes('<code>notes.txt</code>，')
    && bareFileMdHtml.includes('<code>spec.md</code>.')
    && bareFileHost.querySelectorAll('img').length === 0;
  const noNestedCodeOrMangledStar =
    !nestedCodeHtml.includes('<code><code>')
    && !nestedCodeHtml.includes('\u0000')
    && nestedCodeHtml.includes('<code>a*b*c</code>')
    && nestedCodeHtml.includes('<code>see SOUL.md here</code>')
    && nestedCodeHtml.includes('>see <code>foo.md</code> docs</a>');
  const cleanCnHttp = w._homeCleanBody('参考 https://example.com/a/b/c/d/e/f/g/h/i/j/k，然后再修改配置');
  const cleanCnFile = w._homeCleanBody('参考 file:///Users/demo/notes.md，对比A/B测试结果');
  const cleanCodeCall = w._homeCleanBody('调用 handlers[key](payload) 处理请求');
  const cleanBracketNote = w._homeCleanBody('[raw-memory](核心引擎) 默认本地优先');
  const cleanBalancedFile = w._homeCleanBody('[cgo/SOUL.md](file:///Users/demo/My (2026) Notes/SOUL.md)');
  const cleanBalancedWiki = w._homeCleanBody('[Wiki](https://en.wikipedia.org/wiki/Foo_(bar))');
  const graphSublabelProj = w._maHumanizeGraphSublabel(
    { node_kind: 'memory', sublabel: 'demo_proj · 2条' },
    { demo_proj: { display_name: '核心项目' } },
  );

  // 3. REC-256 on Memory Atlas tab
  w.switchTab('memory');
  await new Promise((r) => setTimeout(r, 220));
  const memTab = doc.getElementById('tab-memory');
  const rec256NoDualBanners = memTab.querySelectorAll('.ma-review-notice').length === 0;
  const rec256SingleStrip = memTab.querySelectorAll('.mv2-pending-strip').length === 1;
  const pendingStripText = memTab.querySelector('.mv2-pending-strip')?.textContent || '';
  const rec256CjkLatinSpace = pendingStripText.includes('复核 Record for Agent');
  const rec256ScannableRail = Boolean(memTab.querySelector('.mv2-rail-item .mv2-rail-kind'));
  const rec256CleanDetail = !((memTab.querySelector('.mv2-sheet')?.textContent || '').includes('file:///'));
  // REC-256 narrow uncached provenance scroll: scrollIntoView MUST fire after async provenance finishes rendering
  let narrowDetailScrolls = 0;
  let scrollFiredWhileLoading = false;
  w.eval('STATE.maProvenanceCache = {}');
  Object.defineProperty(w, 'innerWidth', { value: 980, configurable: true });
  w.HTMLElement.prototype.scrollIntoView = function () {
    if (this.classList && this.classList.contains('mv2-detail-wrap')) {
      narrowDetailScrolls += 1;
      if (w.eval('STATE.maProvenanceLoading')) scrollFiredWhileLoading = true;
    }
  };
  memTab.querySelector('.mv2-rail-item[data-ma-action="select-item"]')?.click();
  await new Promise((r) => setTimeout(r, 120));
  const rec256NarrowUncachedScrolledAfterLoad = narrowDetailScrolls >= 1 && !scrollFiredWhileLoading;
  Object.defineProperty(w, 'innerWidth', { value: 1440, configurable: true });

  // 4. REC-257 on Connector Market tab
  w.switchTab('plugins');
  await new Promise((r) => setTimeout(r, 220));
  const plTab = doc.getElementById('tab-plugins');
  const imChip = plTab.querySelector('[data-pl-action="set-category"][data-category="im"]');
  const rec257ChipHasCount = Boolean(imChip && imChip.querySelector('.kcnt') && imChip.textContent.includes('1'));
  imChip?.click();
  const filterBar = plTab.querySelector('.pl-active-filter-bar');
  const rec257FilterBarShown = Boolean(filterBar && filterBar.textContent.includes('即时通讯') && filterBar.textContent.includes('清空筛选'));
  // Re-click active category -> toggles back to all
  plTab.querySelector('[data-pl-action="set-category"][data-category="im"]')?.click();
  const rec257ToggleReset = !plTab.querySelector('.pl-active-filter-bar');
  const zeroCountChip = plTab.querySelector('[data-pl-action="set-category"][data-category="dev"]');
  const rec257ZeroChipDisabled = Boolean(zeroCountChip && zeroCountChip.disabled);

  // 5. REC-258 on Connect Agents tab
  w.switchTab('agents');
  await new Promise((r) => setTimeout(r, 220));
  const agTab = doc.getElementById('tab-agents');
  const rec258NoStatGrid = !agTab.querySelector('.agent-stat-grid');
  const rec258NoDreamCard = !(agTab.textContent || '').includes('记忆整理状态');
  const rec258NoDefaultArchOrHow = !agTab.querySelector('.chub-arch-map') && !agTab.querySelector('.ag-how-card');
  const rec258NoAmberChipOnClients = agTab.querySelectorAll('.agent-card .chip.amber').length === 0;
  const rec258HasCalmSlimTip = Boolean(agTab.querySelector('.chub-tab-bar--unified .chub-slim-tip'));
  const agChildrenBeforeGrid = Array.from(agTab.children).slice(0, Array.from(agTab.children).findIndex((c) => c.classList.contains('agent-grid'))).length;
  agTab.querySelector('[data-ag-action="dismiss-slim-tip"]')?.click();
  const rec258SlimTipDismissed = !agTab.querySelector('.chub-slim-tip');
  agTab.querySelector('[data-ag-action="toggle-how"]')?.click();
  const rec258HowOpensOnDemand = Boolean(doc.querySelector('dialog.ag-how-card[open] nav') && !agTab.querySelector('.ag-how-card'));

  console.log(JSON.stringify({
    errs: w.__errs,
    rec259NoRedundantCopy,
    rec260OuterForgetVisible,
    rec260NoDupInMenu,
    rec255NoFileUrl,
    rec255KeepsLabel,
    rec255SpeakersFormatted,
    rec255SourceDeduped,
    rec255HasSelfRole,
    quotesBeforeAll,
    quotesAfterAll,
    rec255QuoteExpanded,
    atlasCleanPlain,
    atlasCleanHtml,
    xssHasOnAttr,
    noNestedCodeOrMangledStar,
    bareFileSafeAndClean,
    cleanCnHttp,
    cleanCnFile,
    cleanCodeCall,
    cleanBracketNote,
    cleanBalancedFile,
    cleanBalancedWiki,
    graphSublabelProj,
    rec256NoDualBanners,
    rec256SingleStrip,
    rec256CjkLatinSpace,
    rec256ScannableRail,
    rec256CleanDetail,
    rec256NarrowUncachedScrolledAfterLoad,
    rec257ChipHasCount,
    rec257FilterBarShown,
    rec257ToggleReset,
    rec257ZeroChipDisabled,
    rec258NoStatGrid,
    rec258NoDreamCard,
    rec258NoDefaultArchOrHow,
    rec258NoAmberChipOnClients,
    rec258HasCalmSlimTip,
    agChildrenBeforeGrid,
    rec258SlimTipDismissed,
    rec258HowOpensOnDemand,
  }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom_script(tmp_path, "rec255_to_rec260_polish", script)
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"
    assert out["rec259NoRedundantCopy"] is True
    assert out["rec260OuterForgetVisible"] is True
    assert out["rec260NoDupInMenu"] is True
    assert out["rec255NoFileUrl"] is True
    assert out["rec255KeepsLabel"] is True
    assert out["rec255SpeakersFormatted"] is True
    assert out["rec255SourceDeduped"] is True
    assert out["rec255HasSelfRole"] is True
    assert out["quotesBeforeAll"] == 3 and out["quotesAfterAll"] == 4
    assert out["rec255QuoteExpanded"] is True
    assert out["atlasCleanPlain"] == "看 cgo/SOUL.md"
    assert "file:///" not in out["atlasCleanHtml"] and "cgo/SOUL.md" in out["atlasCleanHtml"]
    assert out["xssHasOnAttr"] is False
    assert out["noNestedCodeOrMangledStar"] is True
    assert out["bareFileSafeAndClean"] is True
    assert out["cleanCnHttp"].endswith("，然后再修改配置")
    assert out["cleanCnFile"] == "参考 notes.md，对比A/B测试结果"
    assert out["cleanCodeCall"] == "调用 handlers[key](payload) 处理请求"
    assert out["cleanBracketNote"] == "[raw-memory](核心引擎) 默认本地优先"
    assert out["cleanBalancedFile"] == "cgo/SOUL.md"
    assert out["cleanBalancedWiki"] == "Wiki"
    assert out["graphSublabelProj"] == "核心项目 · 2条"
    assert out["rec256NoDualBanners"] is True
    assert out["rec256SingleStrip"] is True
    assert out["rec256CjkLatinSpace"] is True
    assert out["rec256ScannableRail"] is True
    assert out["rec256CleanDetail"] is True
    assert out["rec256NarrowUncachedScrolledAfterLoad"] is True
    assert out["rec257ChipHasCount"] is True
    assert out["rec257FilterBarShown"] is True
    assert out["rec257ToggleReset"] is True
    assert out["rec257ZeroChipDisabled"] is True
    assert out["rec258NoStatGrid"] is True
    assert out["rec258NoDreamCard"] is True
    assert out["rec258NoDefaultArchOrHow"] is True
    assert out["rec258NoAmberChipOnClients"] is True
    assert out["rec258HasCalmSlimTip"] is True
    assert out["agChildrenBeforeGrid"] == 2
    assert out["rec258SlimTipDismissed"] is True
    assert out["rec258HowOpensOnDemand"] is True

    # Static CSS guards for REC-256 desktop flex-shrink / overflow / equal-height / narrow toolbar wrap
    css = _CSS_PATH.read_text(encoding="utf-8")
    rail_list_m = re.search(r"\.mv2-rail-list,\s*\.mv2-rail-list\.ma-leaf-list\s*\{([^}]*)\}", css)
    assert rail_list_m is not None
    assert "overflow: visible" in rail_list_m.group(1) and "flex: 0 0 auto" in rail_list_m.group(1)
    rail_item_m = re.search(r"\.mv2-rail-item,\s*\.mv2-rail-item\.ma-leaf\s*\{([^}]*)\}", css)
    assert rail_item_m is not None and "flex: 0 0 auto" in rail_item_m.group(1)
    sheet_m = re.search(r"\.mv2-sheet\.ma-sheet\s*\{([^}]*)\}", css)
    assert sheet_m is not None and "flex: 1 1 auto" in sheet_m.group(1)
    util_acts_blocks = re.findall(r"(?m)^\s*\.mv2-sheet-util \.ma-detail-actions\s*\{([^}]*)\}", css)
    assert any("flex: 0 1 auto" in blk for blk in util_acts_blocks)



def test_rec146_vault_single_layer_m3_buttons_and_delegated_flows_jsdom(tmp_path: Path) -> None:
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
    win.__xssTriggered = false;
    win.__fetchCalls = [];
    win.__nativePosts = [];
    win.__copied = [];
    win.confirm = () => true;
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.navigator.clipboard = { writeText: async (v) => { win.__copied.push(v); } };
    win.__vaultUnlocked = false;
    win.fetch = async (url, opts = {}) => {
      const u = String(url);
      win.__fetchCalls.push({ url: u, method: (opts && opts.method) || 'GET' });
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/vault/unlock')) {
        win.__vaultUnlocked = true;
        return ok({ ok: true, owner_token: 'tok-local' });
      }
      if (u.startsWith('/api/vault/lock')) {
        win.__vaultUnlocked = false;
        return ok({ ok: true });
      }
      if (u.startsWith('/api/vault/audit')) {
        return ok({ audit: [{ action: 'vault_read', detail: '读取基础资料', actor: 'agent', created_at: Date.now() }] });
      }
      if (u.startsWith('/api/vault/autofill/')) {
        return ok({
          basic_fields: { full_name: 'Sample User' },
          emails: [{ label: 'Work', address: 'user@example.com' }],
          tier_policy: { full_name: 'agent_readable', emails: 'approval_required' },
        });
      }
      if (u.startsWith('/api/vault/status')) {
        if (!win.__vaultUnlocked) {
          return ok({
            initialized: true,
            unlocked: false,
            pending_requests: [],
            pending_requests_count: 0,
            extension_pairing: { paired: false, pending: [] },
          });
        }
        return ok({
          initialized: true,
          unlocked: true,
          owner_session_valid: true,
          subjects: [{ subject_id: 'self' }, { subject_id: 'acme-corp' }],
          blind_settings: { blind_approval_mode: 'natural_language' },
          extension_pairing: { paired: true, pending: [] },
          pending_requests: [
            {
              id: 'req_1',
              mode: 'blind_grant',
              agent_name: 'dev-agent',
              purpose: 'Fill checkout <img src=x onerror="window.__xssTriggered=true">',
              target_origin: 'https://example.org',
              requested_fields: ['emails'],
            },
          ],
          pending_requests_count: 1,
          records: [
            {
              id: 'rec_1',
              kind: 'person_profile',
              subject_id: 'self',
              label: 'Personal Profile <script>window.__xssTriggered=true</script>',
              field_catalog: [{ field_key: 'full_name', field_label: '姓名', tier: 'agent_readable' }],
              attachments: [{ id: 'att_1', filename: 'id-card.png', mime_type: 'image/png', byte_size: 4096 }],
            },
          ],
        });
      }
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: {} });
      if (u.startsWith('/api/v2/md-memory/index')) return { ok: true, status: 200, json: async () => ({ enabled: false }) };
      if (u.startsWith('/api/memory/atlas')) return ok({ memories: [], decisions: [], summary: {}, user_profile: {}, project_profiles: {} });
      if (u.startsWith('/api/channels/status')) return ok({ channels: [], im_sessions: [], doctors: {} });
      if (u.startsWith('/api/agents/status')) return ok({ clients: [], connected_count: 1, installed_count: 1 });
      if (u.startsWith('/api/plugins')) return ok({ plugins: [] });
      if (u.startsWith('/api/debug/overview')) return ok({ projects: [] });
      if (u.startsWith('/api/v1/feed/memory-diffs')) return ok({ batches: [] });
      if (u.startsWith('/api/v1/dream/config')) return ok({ config: { enabled: true }, scheduler: {}, runners: {} });
      if (u.startsWith('/api/v1/dream/runs')) return ok({ runs: [] });
      return ok({ ok: true });
    };
  },
});

async function run() {
  const w = dom.window;
  const doc = w.document;
  await new Promise((r) => setTimeout(r, 240));
  const tab = doc.getElementById('tab-vault');
  const stateObj = w.eval('STATE');

  // 1. Locked state checks: consistent .tl-head baseline, single Filled button ('解锁'), Enter submits via delegated keydown
  const lockedTlHeads = tab.querySelectorAll('.tl-head').length;
  const lockedH1 = tab.querySelector('.tl-head .tl-title')?.textContent?.trim() || '';
  const lockedSub = tab.querySelector('.tl-head .tl-sub')?.textContent?.trim() || '';
  const lockedFilled = Array.from(tab.querySelectorAll('.md-btn--filled')).map((b) => b.textContent.trim());
  const hasVaultAuthCard = Boolean(tab.querySelector('.vault-auth-card'));
  const pwInput = doc.getElementById('vaultPw');
  pwInput.value = 'demo-passphrase';
  pwInput.dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
  await new Promise((r) => setTimeout(r, 140));

  // 2. Unlocked state checks (exactly one .tl-head, zero double headers)
  const unlockedTlHeads = tab.querySelectorAll('.tl-head').length;
  const unlockedH1 = tab.querySelector('.tl-head .tl-title')?.textContent?.trim() || '';
  const unlockedFilled = Array.from(tab.querySelectorAll('.md-btn--filled')).map((b) => b.textContent.trim());
  const dangerLabels = Array.from(tab.querySelectorAll('.md-btn--danger')).map((b) => b.textContent.trim());
  const modeSegBtns = Array.from(tab.querySelectorAll('[data-v-action="set-blind-mode"]')).map((b) => b.textContent.trim());
  const subjSegBtns = Array.from(tab.querySelectorAll('[data-action="select-vault-subject"]')).map((b) => b.textContent.trim());
  const maskSwitch = tab.querySelector('.md-switch[data-v-action="toggle-masked"]');
  const maskBefore = maskSwitch?.getAttribute('aria-checked');

  // Toggle mask switch via delegated click
  maskSwitch?.click();
  await new Promise((r) => setTimeout(r, 80));
  const maskAfter = tab.querySelector('.md-switch[data-v-action="toggle-masked"]')?.getAttribute('aria-checked');

  // Copy field via delegated click
  tab.querySelector('[data-v-action="copy-field"]')?.click();
  await new Promise((r) => setTimeout(r, 40));

  // Open attachment preview modal via delegated click
  tab.querySelector('[data-v-action="preview-att"]')?.click();
  const previewOpen = !doc.getElementById('previewModal')?.classList.contains('hidden');
  w.closePreviewModal();

  // Open add-record form -> + 添加 becomes tonal, 保存 becomes the sole Filled button
  tab.querySelector('[data-v-action="toggle-form"]')?.click();
  const formFilled = Array.from(tab.querySelectorAll('.md-btn--filled')).map((b) => b.textContent.trim());

  // Load audit log via delegated click
  tab.querySelector('[data-v-action="load-audit"]')?.click();
  await new Promise((r) => setTimeout(r, 80));
  const auditVisible = tab.textContent.includes('读取基础资料');

  // Lock vault via delegated danger button
  tab.querySelector('[data-v-action="vault-lock"]')?.click();
  await new Promise((r) => setTimeout(r, 80));
  const lockedAgain = !stateObj.vault?.unlocked;

  console.log(JSON.stringify({
    errs: w.__errs,
    xssTriggered: w.__xssTriggered,
    lockedTlHeads,
    lockedH1,
    lockedSub,
    lockedFilled,
    hasVaultAuthCard,
    unlockedTlHeads,
    unlockedH1,
    unlockedFilled,
    dangerLabels,
    modeSegBtns,
    subjSegBtns,
    maskBefore,
    maskAfter,
    copiedCount: w.__copied.length,
    previewOpen,
    formFilled,
    auditVisible,
    lockedAgain,
    fetchedUnmaskedAutofill: w.__fetchCalls.some((c) => c.url.includes('/api/vault/autofill/self?masked=false')),
  }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom_script(tmp_path, "vault", script)
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"
    assert out["xssTriggered"] is False
    assert out["hasVaultAuthCard"] is True
    assert out["lockedTlHeads"] == 1 and out["lockedH1"] == "加密资料库"
    assert "本地加密存储" in out["lockedSub"]
    assert out["unlockedTlHeads"] == 1 and out["unlockedH1"] == "加密资料库"
    assert out["lockedFilled"] == ["解锁"]
    assert out["unlockedFilled"] == ["+ 添加"], f"Expected single Filled button '+ 添加', got {out['unlockedFilled']}"
    assert {"锁定", "拒绝", "解除", "删除"}.issubset(set(out["dangerLabels"])), f"Missing danger buttons: {out['dangerLabels']}"
    assert out["modeSegBtns"] == ["自然语言优先", "Touch ID 严格锁"]
    assert out["subjSegBtns"] == ["本人", "acme-corp"]
    assert out["maskBefore"] == "false" and out["maskAfter"] == "true"
    assert out["fetchedUnmaskedAutofill"] is True
    assert out["copiedCount"] == 1
    assert out["previewOpen"] is True
    assert out["formFilled"] == ["保存"]
    assert out["auditVisible"] is True
    assert out["lockedAgain"] is True


def test_rec179_product_copy_dejargon_and_flat_lifecycle_drawer() -> None:
    """REC-179: Guard against engineer jargon leaks and nested box-in-box styling in .dc-lifecycle."""
    forbidden_jargon = (
        "LaunchAgent",
        "程序性规则",
        "规则晋升",
        "生命周期与规则",
        "L0 原文",
        "CLI Runner",
        "AutoDream",
        "主 Feed",
    )
    asset_files = list(sorted(_ASSETS_DIR.glob("*.js"))) + [_CSS_PATH]
    for asset in asset_files:
        text = asset.read_text(encoding="utf-8")
        for term in forbidden_jargon:
            assert term not in text, f"Forbidden engineer jargon {term!r} leaked in {asset.name}"

    today_src = _TODAY_JS.read_text(encoding="utf-8")
    for expected in (
        "开启每日定时整理（电脑休眠错过时，唤醒后自动补跑）",
        "自动忽略无意义切屏与随手浏览（原始记录仍保留可搜）",
        "整理使用的 AI 工具",
        "✓ 每日后台定时已生效",
        "记忆维护建议",
        "建议设为常驻记忆",
        "多天被反复提及，可核对后设为常驻。",
        "打开对应文件，核对内容和原文后可修改类型。",
        "设为常驻",
        "取消常驻",
        "已常驻的记忆",
        "已过期 / 久未用到",
        "恢复生效",
        "暂无待处理建议。",
        "重新加载维护建议",
    ):
        assert expected in today_src, f"Missing plain-Chinese copy {expected!r} in today.js"

    atlas_src = (_ASSETS_DIR / "memory_atlas.js").read_text(encoding="utf-8")
    assert "常驻原则" in atlas_src and "常驻记忆" in atlas_src

    channels_src = (_ASSETS_DIR / "channels.js").read_text(encoding="utf-8")
    assert "内置采集器（后台自动增量同步，也可随时手动同步）" in channels_src

    agents_src = (_ASSETS_DIR / "agents_plugins.js").read_text(encoding="utf-8")
    assert "已复制记忆整理指令，可直接粘贴给 AI 执行" in agents_src

    css_src = _CSS_PATH.read_text(encoding="utf-8")
    lc_match = re.search(r"\.dc-lifecycle\s*\{([^}]*)\}", css_src)
    toggle_match = re.search(r"\.dc-lc-toggle\s*\{([^}]*)\}", css_src)
    row_match = re.search(r"\.dc-lc-row\s*\{([^}]*)\}", css_src)
    assert lc_match and "background: transparent" in lc_match.group(1)
    assert toggle_match and "background: transparent" in toggle_match.group(1) and "border: 0" in toggle_match.group(1)
    assert row_match and "background: transparent" in row_match.group(1)
    assert ".dc-lc-hint" in css_src


def test_rec199_memory_atlas_walkthrough_and_today_drawer_polish_jsdom(tmp_path: Path) -> None:
    """REC-199: Verify snake_case title humanization, markdown cleanup, evidence clamping, flat forms, Escape popover close, Today drawer polish, and emoji-free feedback modal."""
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
    win.__xss = false;
    win.localStorage.setItem('rawmemory_quickstart_dismissed_v1', '1');
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.navigator.clipboard = { writeText: async () => {} };
    const nowMs = Date.now();
    win.fetch = async (url) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/v1/today/pulse')) return ok({ recall: {}, rhythm: { days: [] }, echoes: [], recent_memories: [] });
      if (u.startsWith('/api/v1/dream/config')) {
        return ok({
          config: { enabled: true, auto_triage_noise: true, schedule_hour: 23, schedule_minute: 30, runner_mode: 'auto' },
          scheduler: { schedule_label: '23:30', launchagent_installed: true },
          runners: {
            has_automated_runner: true,
            active_runner: 'agy',
            recommended_runner: 'agy',
            runners: [{ kind: 'agy', label: 'agy CLI Runner', ready: true }],
          },
        });
      }
      if (u.startsWith('/api/v1/dream/runs')) {
        return ok({
          runs: [
            { started_at: nowMs - 3600000, status: 'failed', runner_kind: 'agy', error_message: 'agy Runner timeout' },
          ],
        });
      }
      if (u.startsWith('/api/v1/dream/lifecycle')) return ok({ summary: {}, expiring_soon: [], expired_or_decayed: [], conflicts: [], procedural_candidates: [], active_procedural: [] });
      if (u.startsWith('/api/v1/feed/memory-diffs')) return ok({ batches: [] });
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: {} });
      if (u.startsWith('/api/v2/md-memory/index')) return { ok: true, status: 200, json: async () => ({ enabled: false }) };
      if (u.startsWith('/api/memory/atlas')) {
        return ok({
          user_profile: { static_traits: ['偏好清爽单层卡片'], dynamic_focus: [{ project: 'workspace-ui', text: '走查展开态间距' }] },
          project_profiles: {
            'workspace-ui': { project: 'workspace-ui', display_name: 'Workspace UI', summary: '很长的项目摘要不该堆在目录树里', repos: ['org/workspace-ui'] },
          },
          memories: [
            {
              id: 'mem_priv',
              artifact_type: 'memory',
              kind: 'preference',
              title: '仅本机记录偏好',
              body: '### 标题\n**重要规则**：私密内容仅保存在本地。',
              project: '',
              scope: 'global',
              privacy_tier: 'local_only',
              status: 'active',
              evidence_count: 1,
              shared_evidence_count: 2,
              updated_at: nowMs - 5000,
            },
          ],
          decisions: [
            {
              id: 'dec_snake',
              artifact_type: 'decision',
              kind: 'decision',
              topic: 'local_first_storage_policy',
              statement: '所有原始记录保存在本地数据库，不经云端中转。补充细节用于验证截断与展示。',
              project: 'workspace-ui',
              scope: 'project',
              privacy_tier: 'shareable',
              status: 'active',
              evidence_count: 4,
              shared_evidence_count: 2,
              updated_at: nowMs,
            },
          ],
          summary: { total_memories: 1, total_decisions: 1 },
        });
      }
      if (u.startsWith('/api/memory/provenance/dec_snake')) {
        return ok({
          target_kind: 'decision',
          target_id: 'dec_snake',
          evidence_groups: [
            {
              episode_id: 'ep_1',
              title: '存储边界评审',
              primary_source: 'ai_chat',
              primary_source_label: 'AI 对话',
              events: [
                {
                  raw_id: 'ev_1',
                  source: 'ai_chat',
                  title: '[agent] 确认所有原始记录仅存本机',
                  body_preview: '### 结论\n**确认所有原始记录仅存本机**，并且绝不经云端中转。' + '补充说明文字。'.repeat(18) + '<img src=x onerror="window.__xss=true">',
                  privacy_tier: 'shareable',
                  shared_by_count: 1,
                  exchange_window: [
                    { raw_id: 'ev_0', role: 'prev_context', actor: 'user', quote: '### 问题\n数据存在哪里？' },
                    { raw_id: 'ev_1', role: 'cited', actor: 'assistant', quote: '**确认所有原始记录仅存本机**，不经云端中转。' },
                    { raw_id: 'ev_2', role: 'next_context', actor: 'user', quote: '好的，就按这个方案执行。' },
                  ],
                },
                { raw_id: 'ev_2', source: 'ai_chat', title: '第二条出处', body_preview: '第二条原文内容', privacy_tier: 'shareable', exchange_window: [] },
                { raw_id: 'ev_3', source: 'ai_chat', title: '第三条出处', body_preview: '第三条原文内容', privacy_tier: 'shareable', exchange_window: [] },
                { raw_id: 'ev_4', source: 'ai_chat', title: '第四条出处', body_preview: '第四条原文内容', privacy_tier: 'shareable', exchange_window: [] },
              ],
            },
          ],
          shared_artifacts: [],
          supersession_chain: [],
        });
      }
      if (u.startsWith('/api/agents/status')) return ok({ clients: [], connected_count: 1, installed_count: 1 });
      if (u.startsWith('/api/channels/status')) return ok({ channels: [], im_sessions: [], doctors: {} });
      if (u.startsWith('/api/plugins')) return ok({ plugins: [] });
      if (u.startsWith('/api/vault/status')) return ok({ initialized: true, unlocked: false, pending_requests: [], pending_requests_count: 0 });
      if (u.startsWith('/api/debug/overview')) return ok({ projects: [] });
      if (u.startsWith('/api/feedback/')) return ok({ text: '', items: [] });
      return ok({});
    };
  },
});

async function run() {
  const w = dom.window;
  const doc = w.document;
  await new Promise((r) => setTimeout(r, 260));

  // 1. Organize settings: no redundant 收起 button, no raw Runner / agy leak
  const todayTab = doc.getElementById('tab-today');
  todayTab.querySelector('.hb-sched-pill')?.click();
  await new Promise((r) => setTimeout(r, 40));
  const dcDrawer = doc.querySelector('#tab-organize .dc-drawer');
  const dcText = doc.querySelector('#tab-organize .hb-settings-card')?.textContent || '';
  const hasRedundantCollapse = Array.from(dcDrawer.querySelectorAll('.dc-drawer-foot button')).some((b) => b.textContent.trim() === '收起');
  const hasRawRunnerLeak = /\bRunner\b|\bagy\b/i.test(dcText);

  // 2. Feedback modal: zero emojis on 3 category pills
  w.openFeedbackModal();
  await new Promise((r) => setTimeout(r, 40));
  const fbCats = Array.from(doc.querySelectorAll('#feedbackModalBody .fb-cat-btn')).map((b) => b.textContent.trim());
  w.closeFeedbackModal();

  // 3. Switch to Memory v2 -> starts on 关于我 with mem_priv
  w.switchTab('memory');
  await new Promise((r) => setTimeout(r, 200));
  const memTab = doc.getElementById('tab-memory');
  const aboutRailHtml = memTab.querySelector('.mv2-rail')?.innerHTML || '';
  const privLeafHasAmber = Boolean(memTab.querySelector('.mv2-rail-item[data-id="mem_priv"] .ma-ev-priv-amber'));
  const railHasPreviewBlurb = Boolean(memTab.querySelector('.mv2-rail .ma-leaf-preview'));

  // Switch to 活跃项目 -> dec_snake humanized title & flat 1-line rail
  memTab.querySelector('[data-ma-action="set-lens"][data-value="projects"]')?.click();
  await new Promise((r) => setTimeout(r, 120));
  const projRailHtml = memTab.querySelector('.mv2-rail')?.innerHTML || '';
  const humanizedLeafTitle = memTab.querySelector('.mv2-rail-item[data-id="dec_snake"] .mv2-rail-title')?.textContent?.trim() || '';
  const humanizedSheetTitle = memTab.querySelector('.ma-sheet-title')?.textContent?.trim() || '';
  const treeHasVerboseGlobalSub = aboutRailHtml.includes('跨所有项目与 Agent 自动生效');
  const treeHasRepoPill = projRailHtml.includes('org/workspace-ui');
  const treeHasNoisyShared = Boolean(memTab.querySelector('.mv2-rail .ma-leaf-shared'));

  // Evidence collapsed by default -> click toggle -> deduplication, markdown cleaning, 3-line clamp + 3-item cap
  const evQuotesCollapsed = memTab.querySelectorAll('.ma-ev-quote').length;
  memTab.querySelector('[data-ma-action="toggle-evidence"][data-item-id="dec_snake"]')?.click();
  await new Promise((r) => setTimeout(r, 60));
  const evQuotesBefore = memTab.querySelectorAll('.ma-ev-quote').length;
  const firstEvQuote = memTab.querySelectorAll('.ma-ev-quote')[0];
  const firstEvHasDupTitle = Boolean(firstEvQuote?.querySelector('.ma-ev-title'));
  const firstEvBodyEl = firstEvQuote?.querySelector('.ma-ev-body');
  const firstEvClamped = Boolean(firstEvBodyEl?.classList.contains('is-clamped'));
  const firstEvHasRawMd = (firstEvBodyEl?.textContent || '').includes('**') || (firstEvBodyEl?.textContent || '').includes('###');
  const moreEvBtnTxt = memTab.querySelector('[data-ma-action="toggle-all-evidence"]')?.textContent?.trim() || '';
  memTab.querySelector('[data-ma-action="toggle-all-evidence"]')?.click();
  const evQuotesAfter = memTab.querySelectorAll('.ma-ev-quote').length;

  // Toggle excerpt expand/collapse
  memTab.querySelector('[data-ma-action="toggle-excerpt"][data-raw-id="ev_1"]')?.click();
  const clampedAfterExpand = Boolean(memTab.querySelector('.ma-ev-quote .ma-ev-body')?.classList.contains('is-clamped'));

  // Toggle context window & verify markdown cleaned
  memTab.querySelector('[data-ma-action="toggle-window"][data-raw-id="ev_1"]')?.click();
  const ctxText = memTab.querySelector('.ma-exchange')?.textContent || '';
  const ctxHasRawMd = ctxText.includes('**') || ctxText.includes('###');

  // Edit form: zero nested .ma-card, strictly 1 取消 button, raw snake_case preserved in #ma_ed_title, concise heading
  memTab.querySelector('[data-ma-action="toggle-edit"]')?.click();
  const editCancelCount = Array.from(memTab.querySelectorAll('.ma-detail-col button')).filter((b) => b.textContent.trim().includes('取消')).length;
  const editRawTitleVal = doc.getElementById('ma_ed_title')?.value || '';
  const editHasVerboseChainHint = (memTab.querySelector('.ma-edit-panel')?.textContent || '').includes('保留取代链');
  memTab.querySelector('[data-ma-action="cancel-edit"]')?.click();

  // Compose form: zero nested .ma-card, strictly 1 取消 button across entire #tab-memory
  memTab.querySelector('[data-ma-action="toggle-compose"]')?.click();
  const composeNestedCards = memTab.querySelectorAll('.ma-detail-col .ma-card').length;
  const composeCancelCount = Array.from(memTab.querySelectorAll('button')).filter((b) => b.textContent.trim().includes('取消')).length;
  memTab.querySelector('[data-ma-action="close-compose"]')?.click();

  // Overflow menu Escape key & outside-click close (dispatched on document when focus is on body!)
  memTab.querySelector('[data-ma-action="toggle-more-menu"]')?.click();
  const popOpened = Boolean(memTab.querySelector('.ma-more-pop'));
  doc.dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
  const popClosedByEsc = !memTab.querySelector('.ma-more-pop');

  memTab.querySelector('[data-ma-action="toggle-more-menu"]')?.click();
  doc.body.dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
  const popClosedByOutsideClick = !memTab.querySelector('.ma-more-pop');

  console.log(JSON.stringify({
    errs: w.__errs,
    xss: w.__xss,
    hasRedundantCollapse,
    hasRawRunnerLeak,
    fbCats,
    humanizedLeafTitle,
    humanizedSheetTitle,
    treeHasVerboseGlobalSub,
    treeHasRepoPill,
    treeHasNoisyShared,
    privLeafHasAmber,
    railHasPreviewBlurb,
    evQuotesCollapsed,
    evQuotesBefore,
    evQuotesAfter,
    firstEvHasDupTitle,
    firstEvClamped,
    firstEvHasRawMd,
    moreEvBtnTxt,
    clampedAfterExpand,
    ctxHasRawMd,
    editCancelCount,
    editRawTitleVal,
    editHasVerboseChainHint,
    composeNestedCards,
    composeCancelCount,
    popOpened,
    popClosedByEsc,
    popClosedByOutsideClick,
  }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom_script(tmp_path, "rec199", script)
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"
    assert out["xss"] is False
    assert out["hasRedundantCollapse"] is False
    assert out["hasRawRunnerLeak"] is False
    assert out["fbCats"] == ["遇到 Bug / 报错", "没看懂 / 体验卡顿", "功能建议"]
    assert out["humanizedLeafTitle"] == "所有原始记录保存在本地数据库，不经云端中转"
    assert out["humanizedSheetTitle"] == "所有原始记录保存在本地数据库，不经云端中转"
    assert out["treeHasVerboseGlobalSub"] is False
    assert out["treeHasRepoPill"] is False
    assert out["treeHasNoisyShared"] is False
    assert out["privLeafHasAmber"] is True
    assert out["railHasPreviewBlurb"] is False
    assert out["evQuotesCollapsed"] == 0
    assert out["evQuotesBefore"] == 3 and out["evQuotesAfter"] == 4
    assert out["firstEvHasDupTitle"] is False
    assert out["firstEvClamped"] is True and out["clampedAfterExpand"] is False
    assert out["firstEvHasRawMd"] is False
    assert "查看其余 1 条出处" in out["moreEvBtnTxt"]
    assert out["ctxHasRawMd"] is False
    assert out["editCancelCount"] == 1
    assert out["editRawTitleVal"] == "local_first_storage_policy"
    assert out["editHasVerboseChainHint"] is False
    assert out["composeNestedCards"] == 0
    assert out["composeCancelCount"] == 1
    assert out["popOpened"] is True
    assert out["popClosedByEsc"] is True
    assert out["popClosedByOutsideClick"] is True


def test_today_inline_provenance_disclosure_and_layout_alignment_jsdom(tmp_path: Path) -> None:
    """Clicking 查看来源原话 stays on #today, renders flat inline quotes, jumps honestly to channels/memory, and aligns 1120px width with #memory."""
    css_src = _CSS_PATH.read_text(encoding="utf-8")
    # Static alignment guard: #memory .mv2-header-inner & .mv2-stage match #today .hb-shell (1120px),
    # .mv2-title matches .hb-page-title (20px / 650), and .hb-prov-* uses ZERO hardcoded hex colors.
    mv2_header_m = re.search(r"\.mv2-header-inner\s*\{([^}]*)\}", css_src)
    mv2_stage_m = re.search(r"\.mv2-stage\s*\{([^}]*)\}", css_src)
    mv2_title_m = re.search(r"\.mv2-title\s*\{([^}]*)\}", css_src)
    mv2_split_m = re.search(r"\.mv2-split\s*\{([^}]*)\}", css_src)
    prov_drawer_m = re.search(r"\.hb-prov-drawer\s*\{([^}]*)\}", css_src)
    assert mv2_header_m and "max-width: 1120px" in mv2_header_m.group(1)
    assert mv2_stage_m and "max-width: 1120px" in mv2_stage_m.group(1)
    assert mv2_title_m and "font-size: 20px" in mv2_title_m.group(1) and "font-weight: 650" in mv2_title_m.group(1)
    assert mv2_split_m and "minmax(280px, 340px)" in mv2_split_m.group(1)
    assert prov_drawer_m and "background: transparent" in prov_drawer_m.group(1) and "box-shadow: none" in prov_drawer_m.group(1)
    prov_block_m = re.search(r"/\* Inline single-layer provenance disclosure[\s\S]*?\.hb-prov-act\.is-primary:hover\s*\{[^}]*\}", css_src)
    assert prov_block_m is not None
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", prov_block_m.group(0)), "No hardcoded hex in .hb-prov-* CSS"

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
    win.__fetches = [];
    win.localStorage.setItem('rawmemory_quickstart_dismissed_v1', '1');
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.navigator.clipboard = { writeText: async () => {} };
    win.HTMLElement.prototype.scrollIntoView = function () {};
    const nowMs = Date.now();
    win.fetch = async (url) => {
      const u = String(url);
      win.__fetches.push(u);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/v1/today/pulse')) {
        return ok({
          recall: { total_recalls: 12, active_memories: 3, used_this_week_memories: 2, new_this_week_memories: 2 },
          rhythm: { streak_days: 4, active_sources_count: 2, days: [] },
          recent_feed: [
            {
              id: 'mem_chat_1',
              target_type: 'memory',
              kind: 'preference',
              title: '优先保留原始对话溯源',
              body: '在首页卡片上就地展开来源对话原话，不突然切走当前视图。',
              project: 'raw-memory',
              primary_source: 'ai_chat',
              privacy: 'shareable',
              evidence_count: 2,
              updated_at: nowMs - 1800000,
            },
            {
              id: 'mem_manual_1',
              target_type: 'memory',
              kind: 'manual',
              title: '手动记下的发布前检查清单',
              body: '发版前确认版本号与安装脚本一致。',
              primary_source: 'notes.manual',
              is_manual_only: true,
              privacy: 'local_only',
              evidence_count: 0,
              updated_at: nowMs - 3600000,
            },
            {
              id: 'mem_kn_1',
              target_type: 'memory',
              kind: 'fact',
              title: '本地知识页引用规则',
              body: '知识页保持本地自管目录结构。',
              primary_source: 'knowledge_vault',
              privacy: 'shareable',
              evidence_count: 0,
              updated_at: nowMs - 5400000,
            },
          ],
          recent_memories: [],
          recent_recalls: [],
        });
      }
      if (u.startsWith('/api/v1/feed/memory-diffs')) return ok({ batches: [], unread_count: 0, acknowledged_ids: [], acknowledged_through_ms: 0 });
      if (u.startsWith('/api/v1/connect/overview')) {
        return ok({ sources: { active_count: 1, items: [{ id: 'ai_chat', label: 'AI 对话', active: true }] }, local: { connected_count: 1, connected_names: ['Codex'], paused: false }, remote: { running: false, active_grants_count: 0 } });
      }
      if (u.startsWith('/api/memory/provenance/mem_chat_1')) {
        return ok({
          target_kind: 'memory',
          target_id: 'mem_chat_1',
          evidence_total: 2,
          evidence_groups: [
            {
              episode_id: 'ep_chat_1',
              title: '首页溯源交互评审',
              primary_source: 'ai_chat',
              primary_source_label: 'AI 对话',
              t_start: nowMs - 7200000,
              t_end: nowMs - 7000000,
              events: [
                {
                  raw_id: 'ev_turn_1',
                  source: 'ai_chat',
                  source_label: 'AI 对话',
                  session_id: 'sess_today_01',
                  actor: 'self',
                  t_start: nowMs - 7200000,
                  privacy_tier: 'shareable',
                  body_preview: '点来源对话的时候我只想原地看原话，不要突然把我跳去记忆全景。',
                },
                {
                  raw_id: 'ev_turn_2',
                  source: 'ai_chat',
                  source_label: 'AI 对话',
                  session_id: 'sess_today_01',
                  actor: 'assistant',
                  t_start: nowMs - 7100000,
                  privacy_tier: 'local_only',
                  body_preview: '明白，改为卡片内原地展开来源原话，再提供显式的打开原始对话与记忆全景入口。',
                },
              ],
            },
          ],
          shared_artifacts: [],
        });
      }
      if (u.startsWith('/api/memory/provenance/mem_manual_1') || u.startsWith('/api/memory/provenance/mem_kn_1')) {
        return ok({ target_kind: 'memory', evidence_total: 0, evidence_groups: [], shared_artifacts: [] });
      }
      if (u.startsWith('/api/channels/status')) {
        return ok({ channels: [{ source: 'ai_chat', product_name: 'AI 对话', counts: { total: 2, shareable: 2, local_only: 0 } }], im_sessions: [], doctors: {} });
      }
      if (u.startsWith('/api/channels/ai_chat/sessions')) {
        return ok({
          total_sessions: 1,
          total_turns: 2,
          by_provider: { codex: 2 },
          resolved_session_id: 'sess_today_01',
          sessions: [{ session_id: 'sess_today_01', provider: 'codex', project: 'raw-memory', title: '首页溯源交互评审', preview: '点来源对话的时候', turn_count: 2, user_turns: 1, shareable_count: 2, local_only_count: 0, privacy_tier: 'shareable', last_t_start: nowMs - 7100000 }],
        });
      }
      if (u.startsWith('/api/channels/ai_chat/session/sess_today_01/turns')) {
        return ok({
          session_id: 'sess_today_01',
          total_turns: 2,
          turns: [
            { id: 'ev_turn_1', role: 'user', actor: 'self', provider: 'codex', turn_index: 0, t_start: nowMs - 7200000, privacy_tier: 'shareable', body_text: '点来源对话的时候我只想原地看原话，不要突然把我跳去记忆全景。' },
            { id: 'ev_turn_2', role: 'assistant', actor: 'assistant', provider: 'codex', turn_index: 1, t_start: nowMs - 7100000, privacy_tier: 'local_only', body_text: '明白，改为卡片内原地展开来源原话，再提供显式的打开原始对话与记忆全景入口。' },
          ],
        });
      }
      if (u.startsWith('/api/v1/dream/config')) return ok({ config: { enabled: true }, scheduler: { schedule_label: '23:30' }, runners: {} });
      if (u.startsWith('/api/v1/dream/lifecycle')) return ok({ summary: {}, procedural_candidates: [], active_procedural: [], expiring_soon: [], expired_or_decayed: [], conflicts: [] });
      if (u.startsWith('/api/v1/dream/runs')) return ok({ runs: [] });
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: {} });
      if (u.startsWith('/api/agents/status')) return ok({ clients: [{ id: 'codex', name: 'Codex', connected: true }], connected_count: 1, installed_count: 1 });
      if (u.startsWith('/api/vault/status')) return ok({ initialized: true, unlocked: false, pending_requests: [], pending_requests_count: 0 });
      if (u.startsWith('/api/plugins')) return ok({ plugins: [] });
      if (u.startsWith('/api/debug/overview')) return ok({ projects: [] });
      return ok({});
    };
  },
});

(async () => {
  const w = dom.window;
  const doc = w.document;
  const tick = (ms = 80) => new Promise((r) => setTimeout(r, ms));
  await tick(260);

  w.switchTab('memory-review');
  const tab = doc.getElementById('tab-memory-review');
  tab.querySelector('[data-home-action="set-filter"][data-filter="all"]')?.click();
  await tick(40);

  // Verify closed toggle labels per source type
  const chatToggle = tab.querySelector('.hb-fcard[data-row-key="mem:mem_chat_1"] [data-home-action="toggle-card-provenance"]');
  const manualToggle = tab.querySelector('.hb-fcard[data-row-key="mem:mem_manual_1"] [data-home-action="toggle-card-provenance"]');
  const knToggle = tab.querySelector('.hb-fcard[data-row-key="mem:mem_kn_1"] [data-home-action="toggle-card-provenance"]');

  const chatClosedLabel = chatToggle?.textContent?.trim() || '';
  const manualClosedLabel = manualToggle?.textContent?.trim() || '';
  const knClosedLabel = knToggle?.textContent?.trim() || '';

  // Click 查看来源原话 -> MUST stay on #memory-review, fetch provenance once, render humanized quotes + explicit drill-downs
  const atlasCallsBeforeOpen = winFetchesCount('/api/memory/atlas');
  chatToggle.click();
  await tick(100);
  const tabAfterOpen = w.eval('STATE.tab');
  const atlasCallsAfterOpen = winFetchesCount('/api/memory/atlas');
  const provCalls1 = winFetchesCount('/api/memory/provenance/mem_chat_1');
  const chatOpenBtn = tab.querySelector('.hb-fcard[data-row-key="mem:mem_chat_1"] [data-home-action="toggle-card-provenance"]');
  const chatOpenLabel = chatOpenBtn?.textContent?.trim() || '';
  const drawer = tab.querySelector('.hb-fcard[data-row-key="mem:mem_chat_1"] .hb-prov-drawer');
  const drawerText = drawer?.textContent || '';
  const quoteCount = drawer ? drawer.querySelectorAll('.hb-prov-quote').length : 0;
  const hasJumpDialogueBtn = Boolean(drawer?.querySelector('[data-action="jump-source"][data-source="ai_chat"][data-session-id="sess_today_01"][data-event-id="ev_turn_1"]'));
  const hasOpenAtlasBtn = Boolean(drawer?.querySelector('[data-home-action="open-memory"][data-id="mem_chat_1"][data-expand-evidence="1"]'));
  const leakedRawTokens = /\b(?:self|assistant|shareable|local_only)\b/.test(drawerText);

  // Collapse and re-expand -> must reuse cache without refetching
  chatOpenBtn.click();
  await tick(20);
  const drawerClosed = !tab.querySelector('.hb-fcard[data-row-key="mem:mem_chat_1"] .hb-prov-drawer');
  tab.querySelector('.hb-fcard[data-row-key="mem:mem_chat_1"] [data-home-action="toggle-card-provenance"]').click();
  await tick(40);
  const provCalls2 = winFetchesCount('/api/memory/provenance/mem_chat_1');

  // Manual-only empty evidence fallback stays on #today
  tab.querySelector('.hb-fcard[data-row-key="mem:mem_manual_1"] [data-home-action="toggle-card-provenance"]').click();
  await tick(80);
  const manualFallbackText = tab.querySelector('.hb-fcard[data-row-key="mem:mem_manual_1"] .hb-prov-drawer')?.textContent?.trim() || '';

  // Click 打开原始对话 → inside expanded drawer -> jumps cleanly to #channels ai_chat with .is-jump-focus
  tab.querySelector('.hb-fcard[data-row-key="mem:mem_chat_1"] .hb-prov-drawer [data-action="jump-source"]').click();
  await tick(160);
  const tabAfterJump = w.eval('STATE.tab');
  const chAfterJump = w.eval('STATE.selectedChannel');
  const sessAfterJump = w.eval('STATE.aiSelectedSessionId');
  const focusedTurn = Boolean(doc.querySelector('#tab-channels .ai-turn[data-turn-id="ev_turn_1"].is-jump-focus'));

  function winFetchesCount(prefix) {
    return w.__fetches.filter((u) => u.startsWith(prefix)).length;
  }

  console.log(JSON.stringify({
    errs: w.__errs,
    chatClosedLabel,
    manualClosedLabel,
    knClosedLabel,
    tabAfterOpen,
    atlasCallsDelta: atlasCallsAfterOpen - atlasCallsBeforeOpen,
    provCalls1,
    provCalls2,
    chatOpenLabel,
    quoteCount,
    drawerHasSpeakerMe: drawerText.includes('我'),
    drawerHasSpeakerAi: drawerText.includes('AI'),
    drawerHasChannelCn: drawerText.includes('AI 对话'),
    drawerHasLocalOnlyCn: drawerText.includes('旧版受限记录') && !drawerText.includes('仅本机'),
    drawerHasQuote: drawerText.includes('我只想原地看原话'),
    hasJumpDialogueBtn,
    hasOpenAtlasBtn,
    leakedRawTokens,
    drawerClosed,
    manualFallbackText,
    tabAfterJump,
    chAfterJump,
    sessAfterJump,
    focusedTurn,
  }));
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom_script(tmp_path, "today_inline_prov", script)
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"
    assert out["chatClosedLabel"] == "查看来源原话"
    assert out["manualClosedLabel"] == "查看详情"
    assert out["knClosedLabel"] == "来源知识页"
    assert out["tabAfterOpen"] == "memory-review"
    assert out["atlasCallsDelta"] == 0
    assert out["provCalls1"] == 1 and out["provCalls2"] == 1
    assert out["chatOpenLabel"] == "收起原话"
    assert out["quoteCount"] == 2
    assert out["drawerHasSpeakerMe"] is True
    assert out["drawerHasSpeakerAi"] is True
    assert out["drawerHasChannelCn"] is True
    assert out["drawerHasLocalOnlyCn"] is True
    assert out["drawerHasQuote"] is True
    assert out["hasJumpDialogueBtn"] is True
    assert out["hasOpenAtlasBtn"] is True
    assert out["leakedRawTokens"] is False
    assert out["drawerClosed"] is True
    assert "这条记忆来自手动记录或知识整理，暂无绑定的原始对话摘录。" in out["manualFallbackText"]
    assert out["tabAfterJump"] == "channels"
    assert out["chAfterJump"] == "ai_chat"
    assert out["sessAfterJump"] == "sess_today_01"
    assert out["focusedTurn"] is True


def test_rec263_vault_save_confirmation_modal_jsdom(tmp_path: Path) -> None:
    """REC-263: Show confirmation modal once after successful Vault write, never on cancel/failure, never leaking secrets."""
    css_src = _CSS_PATH.read_text(encoding="utf-8")
    confirm_css_start = css_src.find(".vault-confirm-box")
    confirm_css_end = css_src.find(".modal-body img", confirm_css_start)
    assert confirm_css_start != -1 and confirm_css_end != -1, "Missing .vault-confirm-box CSS section"
    confirm_css = css_src[confirm_css_start:confirm_css_end]
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", confirm_css), "Vault confirmation modal CSS must use tokens, not hex"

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
    win.__unlocked = true;
    win.__saveMode = 'ok';
    win.__importStatus = 'imported';
    win.__recordSaveCount = 0;
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.navigator.clipboard = { writeText: async () => {} };
    win.HTMLElement.prototype.scrollIntoView = function () {};
    win.fetch = async (url, init = {}) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj, text: async () => JSON.stringify(obj) });
      if (u.startsWith('/api/vault/status')) {
        return ok({
          initialized: true,
          unlocked: win.__unlocked,
          owner_token: win.__unlocked ? 'tok_demo' : '',
          subjects: [{ subject_id: 'self', label: '本人', record_count: 0 }],
          records: [],
          pending_requests: [],
        });
      }
      if (u.startsWith('/api/vault/requests')) return ok({ requests: [] });
      if (u.startsWith('/api/vault/extension/pair/status')) return ok({ paired: false, pending: [] });
      if (u.startsWith('/api/vault/autofill/')) return ok({ subject_id: 'self', fields: [] });
      if (u.startsWith('/api/vault/record') && init.method === 'POST') {
        win.__recordSaveCount += 1;
        if (win.__saveMode === 'missing_id') {
          return ok({ ok: true, record: {} });
        }
        if (win.__saveMode === 'slow_ok') {
          await new Promise((r) => setTimeout(r, 60));
          return ok({ ok: true, record: { id: 'vrec_slow_1' } });
        }
        if (win.__saveMode === '422') {
          return { ok: false, status: 422, json: async () => ({ detail: 'missing required field' }), text: async () => 'missing required field' };
        }
        if (win.__saveMode === 'fail') {
          return { ok: false, status: 500, json: async () => ({ detail: 'disk full' }), text: async () => 'disk full' };
        }
        if (win.__saveMode === 'network') {
          throw new Error('offline');
        }
        return ok({ ok: true, record: { id: 'vrec_new_1' } });
      }
      if (u.startsWith('/api/vault/discover-docs/import') && init.method === 'POST') {
        return ok({ ok: true, status: win.__importStatus, record_id: 'vrec_doc_1' });
      }
      if (u.startsWith('/api/vault/discover-docs') && init.method === 'POST') {
        return ok({
          ok: true,
          candidates: [
            {
              candidate_token: 'cand_tok_1',
              doc_family: 'id_card',
              suggested_slot: 'id_front',
              slot_label: '身份证人像面',
              filename: 'sample_doc.png',
              source_label: '本地扫描',
              already_in_vault: false,
            },
          ],
          total_candidates: 1,
        });
      }
      if (u.startsWith('/api/vault/lock')) {
        win.__unlocked = false;
        return ok({ ok: true });
      }
      if (u.startsWith('/api/v1/today/pulse')) return ok({ recall: {}, rhythm: { active_sources_count: 1, days: [] }, echoes: [], recent_memories: [] });
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: {} });
      if (u.startsWith('/api/agents/status')) return ok({ clients: [], connected_count: 0, installed_count: 0 });
      if (u.startsWith('/api/v1/connect/overview')) return ok({ ok: true, sources: { active_count: 0, items: [] }, local: { connected_count: 0, detected_count: 0, clients: [] }, remote: { running: false, grants: [], recent_audit: [] } });
      if (u.startsWith('/api/channels/status')) return ok({ channels: [], im_sessions: [], doctors: {} });
      if (u.startsWith('/api/plugins')) return ok({ plugins: [] });
      if (u.startsWith('/api/v2/md-memory/index')) return { ok: true, status: 200, json: async () => ({ enabled: false }) };
      if (u.startsWith('/api/memory/atlas')) return ok({ memories: [], decisions: [], summary: {}, user_profile: {}, project_profiles: {} });
      if (u.startsWith('/api/debug/overview')) return ok({ projects: [] });
      return ok({});
    };
  },
});

async function run() {
  const w = dom.window;
  const doc = w.document;
  const tick = (ms = 80) => new Promise((r) => setTimeout(r, ms));
  await tick(260);
  const tab = doc.getElementById('tab-vault');
  const modal = doc.getElementById('vaultSaveConfirmModal');
  const isOpen = () => Boolean(modal && !modal.classList.contains('hidden'));

  // 1. Open form and cancel -> modal MUST stay hidden
  tab.querySelector('[data-v-action="toggle-form"]')?.click();
  await tick(30);
  tab.querySelector('[data-v-action="toggle-form"]')?.click();
  await tick(30);
  const openAfterCancel = isOpen();

  // 2. Open form, backend 422 validation fail -> modal MUST stay hidden
  tab.querySelector('[data-v-action="toggle-form"]')?.click();
  await tick(30);
  doc.getElementById('vFormKind').value = 'api_key';
  doc.getElementById('vFormKind').dispatchEvent(new w.Event('change', { bubbles: true }));
  await tick(20);
  w.__saveMode = '422';
  doc.getElementById('vLabel').value = 'Prod API Key Label';
  doc.getElementById('vf_secret_val').value = 'sk-live-secret-99999';
  tab.querySelector('[data-v-action="save-form"]')?.click();
  await tick(80);
  const openAfterValidationFail = isOpen();

  // 3. HTTP 500 failure -> modal MUST stay hidden
  w.__saveMode = 'fail';
  doc.getElementById('vLabel').value = 'Prod API Key Label';
  tab.querySelector('[data-v-action="save-form"]')?.click();
  await tick(80);
  const openAfterHttpFail = isOpen();

  // 4. Network error -> modal MUST stay hidden
  w.__saveMode = 'network';
  tab.querySelector('[data-v-action="save-form"]')?.click();
  await tick(80);
  const openAfterNetworkFail = isOpen();

  // 4b. Malformed 200 lacking record.id -> modal MUST stay hidden
  w.__saveMode = 'missing_id';
  tab.querySelector('[data-v-action="save-form"]')?.click();
  await tick(80);
  const openAfterMissingId = isOpen();

  // 5. Real write success with double-click in-flight dedup -> fires ONCE, modal opens with ZERO secret/label exposure
  const savesBeforeDoubleClick = w.__recordSaveCount;
  w.__saveMode = 'slow_ok';
  const saveBtn = tab.querySelector('[data-v-action="save-form"]');
  saveBtn?.click();
  saveBtn?.click();
  await tick(160);
  const savesDuringDoubleClick = w.__recordSaveCount - savesBeforeDoubleClick;
  const openAfterSuccess = isOpen();
  const modalTitle = doc.getElementById('vaultSaveConfirmTitle')?.textContent?.trim() || '';
  const modalText = modal?.textContent || '';
  const leaksSecretOrLabel = modalText.includes('sk-live-secret-99999') || modalText.includes('Prod API Key Label');

  // 6. Click '知道了' -> closes cleanly; reopen & verify backdrop click closes cleanly
  doc.getElementById('vaultSaveConfirmOkBtn')?.click();
  await tick(20);
  const closedAfterOk = !isOpen();

  w.openVaultSaveConfirmModal('测试背景点击关闭');
  const reopenedForBackdrop = isOpen();
  modal.dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
  await tick(20);
  const closedAfterBackdrop = !isOpen();

  // 7. Doc discovery import: skipped_duplicate must NOT open modal; real import DOES open modal and Escape closes it
  tab.querySelector('[data-v-action="discover-docs"]')?.click();
  await tick(100);
  w.__importStatus = 'skipped_duplicate';
  tab.querySelector('[data-v-action="import-discovered-doc"]')?.click();
  await tick(100);
  const openAfterDupImport = isOpen();

  w.__importStatus = 'imported';
  tab.querySelector('[data-v-action="run-discover-docs"]')?.click();
  await tick(100);
  tab.querySelector('[data-v-action="import-discovered-doc"]')?.click();
  await tick(100);
  const openAfterRealImport = isOpen();
  doc.dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
  await tick(20);
  const closedAfterEsc = !isOpen();

  // 8. Locking Vault closes open modal AND prevents openVaultSaveConfirmModal over locked state
  w.openVaultSaveConfirmModal('锁定前已打开');
  const openBeforeLock = isOpen();
  tab.querySelector('[data-v-action="vault-lock"]')?.click();
  await tick(100);
  const closedAfterLock = !isOpen();
  w.openVaultSaveConfirmModal('锁定后不应弹出');
  const blockedWhileLocked = !isOpen();

  console.log(JSON.stringify({
    errs: w.__errs,
    openAfterCancel,
    openAfterValidationFail,
    openAfterHttpFail,
    openAfterNetworkFail,
    openAfterMissingId,
    savesDuringDoubleClick,
    openAfterSuccess,
    modalTitle,
    leaksSecretOrLabel,
    closedAfterOk,
    reopenedForBackdrop,
    closedAfterBackdrop,
    openAfterDupImport,
    openAfterRealImport,
    closedAfterEsc,
    openBeforeLock,
    closedAfterLock,
    blockedWhileLocked,
  }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom_script(tmp_path, "rec263_vault_save_confirm", script)
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"
    assert out["openAfterCancel"] is False
    assert out["openAfterValidationFail"] is False
    assert out["openAfterHttpFail"] is False
    assert out["openAfterNetworkFail"] is False
    assert out["openAfterMissingId"] is False
    assert out["savesDuringDoubleClick"] == 1
    assert out["openAfterSuccess"] is True
    assert out["modalTitle"] == "已成功保存到 Vault"
    assert out["leaksSecretOrLabel"] is False
    assert out["closedAfterOk"] is True
    assert out["reopenedForBackdrop"] is True
    assert out["closedAfterBackdrop"] is True
    assert out["openAfterDupImport"] is False
    assert out["openAfterRealImport"] is True
    assert out["closedAfterEsc"] is True
    assert out["openBeforeLock"] is True
    assert out["closedAfterLock"] is True
    assert out["blockedWhileLocked"] is True


def test_rec264_about_rail_title_webkit_flex_and_no_store_cache_guards(tmp_path: Path) -> None:
    """REC-264: prevent WebKit vertical collapse of .mv2-rail-title (.ma-leaf-title) and stale WKWebView HTML cache."""
    import re

    from fastapi.testclient import TestClient

    from context_eval.workbench import create_workbench_app

    css_path = (
        Path(__file__).resolve().parents[1]
        / "packages"
        / "eval"
        / "src"
        / "context_eval"
        / "workbench_assets"
        / "workbench.css"
    )
    css = css_path.read_text(encoding="utf-8")

    def _rule_body(selector_pattern: str) -> str:
        m = re.search(selector_pattern + r"\s*\{([^}]*)\}", css, re.S)
        assert m is not None, f"Missing CSS rule matching {selector_pattern}"
        return m.group(1)

    item_body = _rule_body(r"\.mv2-rail-item,\s*\.mv2-rail-item\.ma-leaf")
    assert "flex: 0 0 auto;" in item_body
    assert "overflow: visible;" in item_body
    assert "justify-content: flex-start;" in item_body

    title_body = _rule_body(r"\.mv2-rail-title,\s*\.mv2-rail-item\s+\.ma-leaf-title")
    assert "flex: 0 0 auto;" in title_body, "Must override .ma-leaf-title { flex: 1 } on vertical flex axis"
    assert "width: 100%;" in title_body

    excerpt_body = _rule_body(r"\.mv2-rail-excerpt")
    assert "flex: 0 0 auto;" in excerpt_body

    foot_body = _rule_body(r"\.mv2-rail-foot")
    assert "flex: 0 0 auto;" in foot_body

    # HTTP Cache-Control guards so WKWebView/browsers never serve stale inlined CSS across restarts.
    app = create_workbench_app(tmp_path / "hub")
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    resp_root = client.get("/")
    assert resp_root.status_code == 200
    cc_root = (resp_root.headers.get("cache-control") or "").lower()
    assert "no-store" in cc_root and "no-cache" in cc_root

    resp_css = client.get("/assets/workbench.css")
    assert resp_css.status_code == 200
    cc_css = (resp_css.headers.get("cache-control") or "").lower()
    assert "no-store" in cc_css and "no-cache" in cc_css

    # Native WKWebView must bypass stale URLCache on initial load and explicit reload.
    swift_path = (
        Path(__file__).resolve().parents[1]
        / "native"
        / "RawMemoryApp"
        / "Sources"
        / "RawMemoryApp"
        / "WorkbenchWebView.swift"
    )
    swift_src = swift_path.read_text(encoding="utf-8")
    assert ".reloadIgnoringLocalCacheData" in swift_src
    assert "webView.reloadFromOrigin()" in swift_src
    assert "webView.reload()" not in swift_src
    assert "URLRequest(url: url)" not in swift_src


def test_rec281_vault_modals_plan_a_no_zoom_eye_icon_and_permanent_trust(tmp_path: Path) -> None:
    """REC-281: Plan A workbench Vault modals:
    - #previewModal fixes flex-direction: column, removes click-to-zoom, displays zero-cache badge, and revokes ObjectURLs on close/lock
    - #vaultSaveConfirmModal displays Plan A encryption reassurance without leaking secrets
    - Pending request cards use eye-slash icon for blind modes and support permanent website trust on website origins
    """
    css = (
        Path(__file__).resolve().parents[1]
        / "packages"
        / "eval"
        / "src"
        / "context_eval"
        / "workbench_assets"
        / "workbench.css"
    ).read_text(encoding="utf-8")
    assert "flex-direction: column;" in css
    assert ".vault-preview-img.is-zoomed" not in css

    script = """
const { JSDOM } = require('jsdom');
const fs = require('fs');
const { html } = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

const dom = new JSDOM(html, {
  url: 'http://127.0.0.1:8765/#vault',
  runScripts: 'dangerously',
  beforeParse(win) {
    win.__errs = [];
    win.__revoked = [];
    win.__created = [];
    win.__decidePayloads = [];
    win.__blindSettingsPosts = [];
    win.__trustedHosts = ['https://github.com', 'https://vercel.com'];
    win.__unlocked = true;
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {} });
    win.scrollTo = () => {};
    win.URL.createObjectURL = () => {
      const u = `blob:http://127.0.0.1:8765/mock-${win.__created.length + 1}`;
      win.__created.push(u);
      return u;
    };
    win.URL.revokeObjectURL = (u) => { win.__revoked.push(u); };
    const ok = (obj) => Promise.resolve({ ok: true, status: 200, json: async () => obj, text: async () => JSON.stringify(obj) });
    win.fetch = (url, opts) => {
      const u = String(url);
      if (u.startsWith('/api/vault/status')) {
        return ok({
          initialized: true,
          unlocked: win.__unlocked,
          owner_session_valid: win.__unlocked,
          subjects: [{ subject_id: 'self' }],
          records: [{
            id: 'rec_id1',
            kind: 'identity_doc',
            subject_id: 'self',
            label: '本人身份证',
            field_catalog: [],
            attachments: [{
              attachment_id: 'att_front_1',
              slot: 'id_front',
              slot_label: '身份证人像面',
              label: '身份证正面',
              filename: 'id_front_sample.webp',
              mime_type: 'image/webp',
              byte_size: 120000,
              width: 1920,
              height: 1210,
              access_tier: 'approval_required',
            }],
          }],
          pending_requests: [
            {
              id: 'req_bg_1',
              mode: 'blind_grant',
              agent_name: 'antigravity',
              purpose: '登录 GitHub 检查发布',
              target_origin: 'https://github.com',
              requested_fields: ['username', 'password'],
              requested_field_labels: { username: '登录账号', password: '登录密码' },
            },
            {
              id: 'req_http_1',
              mode: 'blind_http',
              agent_name: 'codex',
              purpose: '调用部署状态接口',
              target_origin: 'https://api.vercel.com',
              http_method: 'GET',
              http_url: 'https://api.vercel.com/v6/deployments',
              requested_fields: [],
              attachment_summaries: [],
            },
            {
              id: 'req_exec_1',
              mode: 'blind_exec',
              agent_name: 'codex',
              purpose: '本地执行发布脚本',
              command: ['python3', 'release.py'],
              requested_fields: [],
            },
            {
              id: 'req_t2_1',
              mode: 'scoped_fields',
              agent_name: 'antigravity',
              purpose: '填写联系手机',
              target_origin: 'https://vendor.example.com',
              requested_fields: ['phone'],
            },
          ],
          pending_requests_count: 4,
          blind_settings: { blind_approval_mode: 'natural_language', trusted_hosts: win.__trustedHosts },
          extension_pairing: { paired: false, pending: [] },
        });
      }
      if (u.startsWith('/api/vault/blind-settings') && opts && opts.method === 'POST') {
        const body = JSON.parse(opts.body || '{}');
        win.__blindSettingsPosts.push(body);
        if (Array.isArray(body.trusted_hosts)) win.__trustedHosts = body.trusted_hosts;
        return ok({ blind_approval_mode: 'natural_language', trusted_hosts: win.__trustedHosts });
      }
      if (u.startsWith('/api/vault/requests/')) {
        if (opts && opts.method === 'POST') {
          win.__decidePayloads.push({ url: u, body: JSON.parse(opts.body || '{}') });
          return ok({ ok: true });
        }
        return ok({ requests: [] });
      }
      if (u.startsWith('/api/vault/attachment/')) {
        return Promise.resolve({
          ok: true,
          status: 200,
          blob: async () => new win.Blob(['fake-img'], { type: 'image/webp' }),
        });
      }
      if (u.startsWith('/api/vault/autofill/')) {
        return ok({ basic_fields: {}, phones: [], emails: [], addresses: [], documents: [], bank_accounts: [], payment_cards: [], credentials: [], api_keys: [], custom_fields: {}, tier_policy: {} });
      }
      if (u.startsWith('/api/vault/lock')) {
        win.__unlocked = false;
        return ok({ ok: true });
      }
      if (u.startsWith('/api/vault/extension/pair/status')) return ok({ paired: false, pending: [] });
      if (u.startsWith('/api/v1/today/pulse')) return ok({ recall: {}, rhythm: { active_sources_count: 1, days: [] }, echoes: [], recent_memories: [] });
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: {} });
      if (u.startsWith('/api/agents/status')) return ok({ clients: [], connected_count: 0, installed_count: 0 });
      if (u.startsWith('/api/v1/connect/overview')) return ok({ ok: true, sources: { active_count: 0, items: [] }, local: { connected_count: 0, detected_count: 0, clients: [] }, remote: { running: false, grants: [], recent_audit: [] } });
      if (u.startsWith('/api/channels/status')) return ok({ channels: [], im_sessions: [], doctors: {} });
      if (u.startsWith('/api/plugins')) return ok({ plugins: [] });
      if (u.startsWith('/api/v2/md-memory/index')) return { ok: true, status: 200, json: async () => ({ enabled: false }) };
      if (u.startsWith('/api/memory/atlas')) return ok({ memories: [], decisions: [], summary: {}, user_profile: {}, project_profiles: {} });
      if (u.startsWith('/api/debug/overview')) return ok({ projects: [] });
      return ok({});
    };
  },
});

async function run() {
  const w = dom.window;
  const doc = w.document;
  const tick = (ms = 90) => new Promise((r) => setTimeout(r, ms));
  await tick(260);
  const tab = doc.getElementById('tab-vault');

  // 1. Eye-slash blind icon chip, blind_exec label, strict permanent trust gating, & revoke UI
  const blindChips = tab.querySelectorAll('.vault-blind-chip').length;
  const trustBg = doc.getElementById('vreqTrust_req_bg_1');
  const trustHttp = doc.getElementById('vreqTrust_req_http_1');
  const trustT2 = doc.getElementById('vreqTrust_req_t2_1');
  const execLabeledCorrectly = (tab.textContent || '').includes('命令注入');
  const trustLabelText = trustBg?.parentElement?.textContent || '';
  if (trustHttp) trustHttp.checked = true;
  tab.querySelector('[data-v-action="decide-request"][data-req-id="req_http_1"][data-approve="1"]')?.click();
  await tick(90);
  const httpTrustPayload = w.__decidePayloads.find((p) => p.url.includes('req_http_1'))?.body || null;

  // Revoke a permanently trusted host via Vault UI
  tab.querySelector('[data-v-action="remove-trusted-host"][data-host="https://github.com"]')?.click();
  await tick(90);
  const revokedTrustedHostOk = w.__blindSettingsPosts.some(
    (b) => Array.isArray(b.trusted_hosts) && !b.trusted_hosts.includes('https://github.com') && b.trusted_hosts.includes('https://vercel.com')
  );

  // 2. Preview modal: slot badge split, no click-to-zoom, security badge visible, close scrubs DOM & lock revokes ObjectURLs
  tab.querySelector('[data-v-action="preview-att"]')?.click();
  await tick(90);
  const previewModal = doc.getElementById('previewModal');
  const slotBadgeText = doc.getElementById('previewSlotBadge')?.textContent?.trim() || '';
  const previewTitleText = doc.getElementById('previewTitle')?.textContent?.trim() || '';
  const previewSecText = previewModal?.querySelector('.vault-preview-sec-badge')?.textContent?.trim() || '';
  const img = doc.getElementById('previewModalImg');
  img?.click();
  const zoomedAfterClick = Boolean(img && img.classList.contains('is-zoomed'));
  w.closePreviewModal();
  const closedTitleScrubbed = doc.getElementById('previewTitle')?.textContent?.trim() === '加密附件预览'
    && !doc.getElementById('previewTitle')?.hasAttribute('title')
    && doc.getElementById('previewSlotBadge')?.classList.contains('hidden')
    && doc.getElementById('previewDownloadLink')?.classList.contains('hidden');

  // 3. Save confirm modal reassurance pill
  w.openVaultSaveConfirmModal('测试加密落盘确认');
  const confirmMetaText = doc.querySelector('#vaultSaveConfirmModal .vault-confirm-meta')?.textContent?.trim() || '';
  w.closeVaultSaveConfirmModal();

  // 4. Locking revokes all tracked blob URLs
  tab.querySelector('[data-v-action="vault-lock"]')?.click();
  await tick(90);
  const allRevoked = w.__created.length > 0 && w.__created.every((u) => w.__revoked.includes(u));

  console.log(JSON.stringify({
    errs: w.__errs,
    blindChips,
    hasTrustBg: Boolean(trustBg),
    hasTrustHttp: Boolean(trustHttp),
    hasTrustT2: Boolean(trustT2),
    execLabeledCorrectly,
    trustLabelHasPermanent: trustLabelText.includes('以后永远信任该网站'),
    httpTrustSent: Boolean(httpTrustPayload && httpTrustPayload.trust_origin === true),
    revokedTrustedHostOk,
    slotBadgeText,
    previewTitleText,
    previewSecText,
    zoomedAfterClick,
    closedTitleScrubbed,
    confirmMetaText,
    allRevoked,
  }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom_script(tmp_path, "rec281_vault_modals_plan_a", script)
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"
    assert out["blindChips"] >= 3
    assert out["hasTrustBg"] is True
    assert out["hasTrustHttp"] is True
    assert out["hasTrustT2"] is False, "T2 scoped_fields must not expose global T3 trusted_hosts toggle"
    assert out["execLabeledCorrectly"] is True
    assert out["trustLabelHasPermanent"] is True
    assert out["httpTrustSent"] is True
    assert out["revokedTrustedHostOk"] is True
    assert out["slotBadgeText"] == "身份证人像面"
    assert "id_front_sample.webp" in out["previewTitleText"]
    assert "锁定即擦除" in out["previewSecText"]
    assert out["zoomedAfterClick"] is False
    assert out["closedTitleScrubbed"] is True
    assert "AES-256-GCM" in out["confirmMetaText"]
    assert out["allRevoked"] is True





def test_inventory_inert_evidence_discard_and_owner_take(tmp_path: Path) -> None:
    script = r"""
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const assert = require('node:assert/strict');
const {html} = JSON.parse(fs.readFileSync(process.argv[1]));
const bad='<img src=x onerror=fail()> & "text"';
const task={id:'one', status:'agent',title:bad, next_step:'revise', version:1, owner:'agent', project:'exhibit',
    kinds:['project'], can_dispatch:true, attempts:[],history:[],last_ms:1700000000000,
    evidence:[{id:'ev_one',at:1700000000000,quote:bad,role:'self',event:'request',related:[],session_id:'s1'}],
    targets:{items:[{mode:'original',handle:'ev_one'}]}};
let offline=false, sent=0,discarded=0;
const calls=[];
const dom = new JSDOM(html,{url:'http://127.0.0.1:8765/#todos',runScripts:'dangerously',pretendToBeVisual:true,
 beforeParse(win){
    win.matchMedia=()=>({matches:false, addEventListener(){},removeEventListener(){}});
    win.fetch=async (url,options={})=>{
      const ok=value=>({ok:true,status:200,json:async()=>JSON.parse(JSON.stringify(value))});
      if(!url.startsWith('/api/todos'))return ok({completed:true,items:[],channels:[],summary:{},agents:[]});
      calls.push(url);
      assert.equal(options.headers["X-Raw-Memory-Workbench"],"todos");
      if(offline)throw Error('offline');
      if(url.endsWith('history=true'))return ok({items:[task],more:false,processed:1,as_of_ms:1700000000000});
      if(url.endsWith('/preview'))return ok({id:'one',version:1,target:{host:'demo',project:bad,session_id:'s1'},
         dispatch:'one-send', expires:Date.now()+180000,
         token:'opaque',material:'instructions\n'+JSON.stringify({next_step:bad,evidence:[]})});
      if(url.endsWith('/discard')) {discarded++;return ok({discarded:true});}
      if(url.endsWith('/confirm')) {sent++;return ok({});}
      if(url.endsWith('/action')){
        const body=JSON.parse(options.body);
        assert.equal(body.op,'take');assert.equal(body.version,1);
        Object.assign(task,{version:2,manual:'taken',status:'self',owner:'self',can_dispatch:false});
        return ok({id:task.id,version:2});
      }
      return ok(task);
    };
 }});
const w=dom.window, doc=w.document, $=q=>doc.querySelector('#tab-todos '+q);
const act=op=>$('[data-td="'+op+'"]');
const tick=()=>new Promise(r=>setTimeout(r,25));
(async()=>{
 for(let n=0;n<40&&!act("resume");n++) await tick();
 assert.ok(act("resume"));assert.ok($('.td-quote').textContent.includes(bad));assert.ok(!$('img'));
 act("resume").click();await tick();
 assert.ok($('dialog[open]'));assert.ok(!$('img'));
 assert.ok($('#td-clock').textContent.includes('后失效'));
 act('send').click();await tick();
 assert.equal(sent,0);
 act('close').click();await tick();assert.equal(discarded,1);
 assert.equal($('dialog').textContent,'');
 act('take').click();await tick();
 assert.ok(!act('resume'));assert.equal($('.td-overline strong').textContent,'我来做');
 assert.ok(!w.localStorage.getItem("todos"));
 offline=true;w.openWorkInventory();await tick();
 assert.ok(!$('.td-quote'));assert.ok(!$('.td-row'));assert.ok(act("reload"));
 w.closeWorkInventory();
 assert.equal(doc.getElementById('tab-todos').innerHTML,'');
 console.log(JSON.stringify({sent,discarded,count:calls.length}));dom.window.close();process.exit(0);
})().catch(e=>{console.error(e);process.exit(1);});
"""
    result = _run_jsdom_script(tmp_path, "inventory", script)
    assert result["sent"] == 0 and result["discarded"] == 1 and result["count"] >= 7


def test_inventory_expiry_pause_retry_and_tab_lifetime(tmp_path: Path) -> None:
    result = _run_jsdom_script(tmp_path, "inventory_lifetime", r"""
const {JSDOM} = require("jsdom");
const assert = require("node:assert/strict");
const {html}=JSON.parse(require("node:fs").readFileSync(process.argv[1]));
const card={id:"ink",status:"agent",project:"ink",owner:"agent",title:"Paper sheets",version:1,
  kinds:["project"],can_dispatch:true,evidence:[],attempts:[],history:[],
  targets:{items:[{mode:"original",handle:"origin"}]}};
const ok=value=>({ok:true,json:async()=>JSON.parse(JSON.stringify(value))});
let previews=0, discards=0, sends=0, scans=0, release, paused=false, deferred, failLookup=false;
const dom=new JSDOM(html,{url:"http://127.0.0.1:8765/#todos",runScripts:"dangerously",pretendToBeVisual:true,
 beforeParse(win){
  win.matchMedia=()=>({matches:false,addEventListener(){},removeEventListener(){}});
  win.fetch=async(url,opt={})=>{
    if (!url.startsWith("/api/todos"))return ok({completed:true,items:[],channels:[],summary:{},agents:[]});
    if (url.endsWith("history=true"))return ok({items:[card],as_of_ms:Date.now(),processed:1,
        more:false,dispatch_paused:paused});
    if (url.endsWith("/scan")) {
      scans++;
      await new Promise(resolve=>release=resolve);
      return ok({more:true,processed:17});
    }
    if (url.endsWith("/sources/search") && failLookup) throw Error("offline");
    if (url.endsWith("/discard")) {discards++; return ok({discarded:true});}
    if (url.endsWith("/confirm")) {sends++; return ok({});}
    if (url.endsWith("/preview")) {
      previews++;
      return ok({id:"ink",version:1,token:"p"+previews,dispatch:"d"+previews,
        expires:Date.now()+(previews===1?-1:180000),target:{host:"demo",project:"ink",session_id:"A"},
        material:previews===3?"malformed":"summary\n"+JSON.stringify({next_step:"print",evidence:[]})});
    }
    if (url.endsWith("/action")) {await new Promise(resolve=>deferred=resolve);return ok({});}
    return ok({...card,dispatch_paused:paused});
  };
 }});
const w=dom.window,root=w.document.getElementById("tab-todos");
const $=q=>root.querySelector(q), act=op=>$("dialog[open] [data-td="+op+"]")||$("[data-td="+op+"]");
const wait=()=>new Promise(r=>setTimeout(r,30));
const click=async op=>{assert.ok(act(op),op);act(op).click();await wait();};
(async()=>{
 for(let i=0;i<60&&!act("resume");i++)await wait();
 await click("resume");
 assert.equal(act("send"),null);
 assert.match($("#td-clock").textContent,/过期/);
 assert.equal(discards,1);
 await click("resume");assert.ok(act("send"));await click("close");
 assert.equal(discards,2);
 await click("resume");assert.equal(act("send"),null);
 assert.match($("dialog").textContent,/不完整/);await click("close");
 assert.equal(discards,3);assert.equal(sends,0);
 paused=true;w.openWorkInventory();await wait();
 assert.ok(!act("resume") && !act("choose") && act("take"));
 assert.match($(".td-route").textContent,/已暂停/);
 paused=false;w.openWorkInventory();await wait();
 await click("lookup");$("#td-source-query").value="a paper";
 failLookup=true;await click("lookup-run");
 assert.equal($("#td-source-query").value,"a paper");
 assert.match($("#td-problem").textContent,/本机/);
 await click("close");
 const search=$("#td-search");search.value="missing";search.dispatchEvent(new w.Event("input",{bubbles:true}));
 assert.ok(act("reset"));await click("reset");
 assert.equal($("#td-search").value,"");
 await click("sync");await click("pause-scan");release();await wait();
 assert.equal(scans,1);assert.ok($("#td-scan").hidden);
 await click("take");
 w.closeWorkInventory();w.openWorkInventory();await wait();
 assert.ok(act("resume"));await click("resume");assert.ok(act("send"));
 deferred();await wait();assert.ok(act("send"));
 await click("close");
 console.log(JSON.stringify({sends,discards,scans}));
 w.close();process.exit(0);
})().catch(err=>{console.error(err);process.exit(1);});
""")
    assert result == {"sends": 0, "discards": 4, "scans": 1}


def test_rec346_vault_unlock_requires_deliberate_keychain_interaction(tmp_path: Path) -> None:
    """Exercise the actual unlock card and bridge. Never contact macOS or a running hub."""
    result = _run_jsdom_script(tmp_path, "rec346", r"""
const { JSDOM } = require("jsdom");
const assert = require("node:assert/strict");
const data = JSON.parse(require("fs").readFileSync(process.argv[1], "utf-8"));
let keychain = false, previous = false, rejectPassword = false, initialized = true;
let saves = 0, requests = 0;
const touches = [], notices = [], saveChoices = [];
const dom = new JSDOM(data.html, {
  url: "http://127.0.0.1:8765/#vault", runScripts: "dangerously", pretendToBeVisual: true,
  beforeParse(win) {
    win.matchMedia = () => ({matches: false, addEventListener() {}, removeEventListener() {}});
    win.webkit = {messageHandlers: {nativeAction: {postMessage(msg) {
      const answer = {requestId: msg.requestId, ok: true};
      if (msg.action === "vaultNativeStatus") {
        answer.hasKeychainPassphrase = keychain;
        if (previous !== undefined) answer.needsKeychainConfirmation = previous;
      } else if (msg.action === "vaultTouchIDUnlock") {
        touches.push([msg.allowPreviousKeychain, msg.rememberShortcut]);
        answer.ok = false;
        answer.error = "已取消验证。请改用资料库主口令。";
      } else if (msg.action === "vaultSaveKeychain") {
        saves++;
        saveChoices.push([msg.saveForTouchID, msg.enableBlindDelegate]);
        answer.ok = false;
      }
      queueMicrotask(() => win.__onNativeActionResult(answer));
    }}}};
    win.fetch = async (url) => {
      const path = String(url);
      const ok = body => ({ok: true, status: 200, json: async () => body});
      if (path === "/api/vault/status") return ok({ initialized, unlocked: false });
      if (path === "/api/vault/unlock") {
        requests++;
        if (rejectPassword === "missingToken") return ok({unlocked: true});
        if (rejectPassword) return {ok: false, status: 401, json: async () => ({detail: "incorrect passphrase"})};
        return ok({ok: true, unlocked: true, owner_token: "test-only"});
      }
      return ok({});
    };
  }
});
const w = dom.window, d = w.document;
const box = () => d.getElementById("vaultSaveKeychainCb");
const pw = () => d.getElementById("vaultPw");
const button = name => d.querySelector('[data-v-action="' + name + '"]');
const tick = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  await tick();
  w.showToast = msg => notices.push(msg);
  await w.loadVault();
  assert.equal(box().checked, false);
  pw().value = "fixture";
  button("vault-auth").click();
  button("vault-auth").click();
  await tick();
  assert.equal(requests, 1);
  assert.equal(saves, 0);

  rejectPassword = true;
  pw().value = "fixture";
  box().checked = true;
  await w.vaultAuth("unlock");
  assert.equal(saves, 0);
  rejectPassword = "missingToken";
  await w.vaultAuth("unlock");
  assert.equal(saves, 0);
  assert.match(d.getElementById("vaultAuthErr").textContent, /未保存/);
  rejectPassword = false;
  pw().value = "fixture";
  await w.vaultAuth("unlock");
  assert.equal(saves, 1);
  assert.deepEqual(saveChoices, [[true, undefined]]);
  assert.match(notices.at(-1), /已解锁.*未能确认/);

  keychain = true;
  previous = true;
  await w.loadVault();
  assert.equal(button("touch-id-unlock"), null);
  assert.equal(box(), null);
  const old = button("confirm-keychain");
  assert.equal(old.closest("details").open, false);
  assert.match(old.closest("details").textContent, /登录密码/);
  assert.deepEqual(touches, []);
  old.closest("details").open = true;
  const shortcut = d.getElementById("vaultRememberShortcut");
  assert.equal(shortcut.checked, false);
  old.click();
  await tick();
  assert.deepEqual(touches, [[true, false]]);
  shortcut.checked = true;
  old.click();
  await tick();
  assert.equal(shortcut.checked, false);
  assert.deepEqual(touches, [[true, false], [true, true]]);
  assert.equal(d.activeElement, pw());
  assert.match(d.getElementById("vaultAuthErr").textContent, /主口令/);
  pw().value = "fixture";
  await w.vaultAuth("unlock");
  assert.equal(saves, 1);
  previous = false;
  await w.loadVault();
  assert.equal(button("confirm-keychain"), null);
  button("touch-id-unlock").click();
  await tick();
  assert.deepEqual(touches, [[true, false], [true, true], [false, false]]);

  // A failed shortcut read invalidates the receipt. Metadata refresh must
  // offer explicit recovery, never retry the secret or clear a typed password.
  const original = pw();
  original.value = "typed fixture";
  previous = true;
  await w.vaultTouchIDUnlock();
  assert.equal(button("touch-id-unlock"), null);
  assert.ok(button("confirm-keychain"));
  assert.equal(box(), null);
  assert.equal(pw(), original);
  assert.equal(pw().value, "typed fixture");
  assert.equal(d.activeElement, pw());
  assert.match(d.getElementById("vaultAuthErr").textContent, /主口令/);
  assert.equal(touches.length, 4);

  initialized = false;
  for (previous of [true, false]) {
    await w.loadVault();
    assert.equal(pw().dataset.authMode, "init");
    assert.equal(button("touch-id-unlock"), null);
    assert.equal(button("confirm-keychain"), null);
    assert.equal(box(), null);
  }
  keychain = false;
  await w.loadVault();
  assert.equal(box().checked, false);
  initialized = true;

  // A workbench update may precede the native update. Drop cached capabilities.
  for (previous of [undefined, "false"]) {
    for (keychain of [true, false]) {
      await w.loadVault();
      assert.ok(pw());
      assert.equal(box(), null);
      assert.equal(button("touch-id-unlock"), null);
      assert.equal(button("confirm-keychain"), null);
      await w.vaultTouchIDUnlock();
      await w.vaultTouchIDUnlock(true);
    }
  }
  assert.equal(touches.length, 4);
  pw().value = "fixture";
  await w.vaultAuth("unlock");
  assert.equal(saves, 1);
  console.log(JSON.stringify({saves, requests}));
})().catch(err => {console.error(err); process.exitCode = 1;}).finally(() => w.close());
""")
    assert result == {"saves": 1, "requests": 6}
