"""Tests for REC-147: Memory Atlas/Graph, Raw Channels & Agents/Plugins Single-Layer M3 Alignment + Top-5 Sidebar Projects."""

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
_ATLAS_JS = _ASSETS_DIR / "memory_atlas.js"
_GRAPH_JS = _ASSETS_DIR / "memory_graph.js"
_AGENTS_JS = _ASSETS_DIR / "agents_plugins.js"
_CORE_JS = _ASSETS_DIR / "core.js"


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


def _extract_rule_block(css: str, selector: str) -> str:
    pattern = re.compile(rf"(?:^|\n)\s*{re.escape(selector)}\s*\{{([^}}]*)\}}", re.MULTILINE)
    matches = pattern.findall(css)
    assert matches, f"CSS rule block not found for selector: {selector}"
    return "\n".join(matches)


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


def test_rec147_static_hygiene_and_single_layer_css_rules() -> None:
    node_bin = shutil.which("node")
    assert node_bin, "node binary required for JS syntax checks"
    for js_file in sorted(_ASSETS_DIR.glob("*.js")):
        chk = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True, timeout=10.0)
        assert chk.returncode == 0, f"Syntax error in {js_file.name}: {chk.stderr}"

    inline_re = re.compile(r"\bon(?:click|change|input|keydown|dblclick)\s*=", re.IGNORECASE)
    for path in (_ATLAS_JS, _GRAPH_JS, _AGENTS_JS):
        assert not inline_re.search(path.read_text(encoding="utf-8")), f"{path.name} must not contain inline DOM handlers"

    core_src = _CORE_JS.read_text(encoding="utf-8")
    rs_match = re.search(r"function renderSidebar\(\) \{[\s\S]*?\n\}", core_src)
    assert rs_match is not None and not inline_re.search(rs_match.group(0))

    css = _CSS_PATH.read_text(encoding="utf-8")
    assert css.count("{") == css.count("}"), "Unbalanced CSS braces in workbench.css"
    assert ".hidden { display: none !important; }" in css
    assert "body.native-macos .ma-topbar { padding-top: 22px; }" in css
    assert "body.native-macos .ma-detail-col .detail-head { padding-top: 13px; }" in css
    assert not re.search(
        r"https?://(?:fonts\.googleapis|fonts\.gstatic|cdn\.|unpkg\.com|cdn\.jsdelivr|cdnjs\.cloudflare|esm\.sh)",
        css,
        flags=re.IGNORECASE,
    ), "External CDN URLs are forbidden"

    # Single-layer Memory Atlas leaf stack & standalone .ma-leaf cards
    leaf_stack = _extract_rule_block(css, ".ma-leaf-list.ma-leaf-stack")
    assert "background: transparent" in leaf_stack and "border: 0" in leaf_stack and "box-shadow: none" in leaf_stack
    assert "gap: 8px" in leaf_stack

    leaf_card = _extract_rule_block(css, ".ma-leaf")
    assert "--md-sys-color-surface-card" in leaf_card and "--md-sys-shape-corner-md" in leaf_card and "--card-shadow" in leaf_card

    flat_row = _extract_rule_block(css, ".ma-flat-rows .ma-related-row")
    assert "background: transparent" in flat_row and "border: 0" in flat_row

    assert ".sb-proj-more" in css


def test_rec147_memory_atlas_single_layer_and_m3_buttons_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const data = JSON.parse(fs.readFileSync(process.argv[1], 'utf-8'));

const dom = new JSDOM(data.html, {
  url: 'http://127.0.0.1:8765/#memory',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.__errs = [];
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.navigator.clipboard = { writeText: async () => {} };
    const now = Date.now();
    win.fetch = async (url) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/v2/md-memory/index')) return { ok: true, status: 200, json: async () => ({ enabled: false }) };
      if (u.startsWith('/api/memory/atlas')) {
        return ok({
          user_profile: { static_traits: ['偏好克制单层卡片'], dynamic_focus: [{ project: 'atlas-ui', text: '收官 Track A Phase 3' }] },
          project_profiles: { 'atlas-ui': { summary: '工作台可视化与交互模块', repos: ['repo/atlas-ui'] } },
          memories: [
            {
              id: 'mem_1',
              kind: 'preference',
              title: '每个主视图最多保留一个高饱和主按钮',
              body: '保持按钮层级清晰：主动作 Filled，次动作 Tonal/Outlined，危险动作独立隔离。',
              project: 'atlas-ui',
              privacy_tier: 'shareable',
              evidence_count: 2,
              shared_evidence_count: 1,
              updated_at: now - 300000,
              evidence_sources: ['ai_chat'],
              tags: ['M3', 'UI'],
            },
          ],
          decisions: [
            {
              id: 'dec_1',
              topic: '采用纯 SVG 确定性分层溯源图',
              statement: '零外部 CDN 依赖，保持本地秒开与稳定布局。',
              project: 'atlas-ui',
              privacy_tier: 'shareable',
              status: 'active',
              evidence_count: 1,
              updated_at: now - 600000,
            },
          ],
          summary: { active_memories: 1, active_decisions: 1 },
        });
      }
      if (u.startsWith('/api/memory/provenance/')) {
        return ok({
          target: { id: 'mem_1', artifact_type: 'memory', kind: 'preference', title: '每个主视图最多保留一个高饱和主按钮', body: '正文内容' },
          episodes: [
            {
              id: 'ep_1',
              title: '设计体系评审',
              primary_source: 'ai_chat',
              t_start: now - 500000,
              t_end: now - 400000,
              events: [
                {
                  id: 'raw_1',
                  source: 'ai_chat',
                  title: '按钮层级讨论',
                  snippet: '主动作仅保留一个 Filled 按钮。',
                  t_start: now - 450000,
                  exchange_window: [
                    { id: 'raw_0', role: 'prev_context', actor: 'user', text: '按钮样式有点太多了' },
                    { id: 'raw_1', role: 'cited', actor: 'assistant', text: '主动作仅保留一个 Filled 按钮。' },
                  ],
                },
              ],
            },
          ],
          shared_artifacts: [{ id: 'dec_1', artifact_type: 'decision', kind: 'decision', title: '采用纯 SVG 确定性分层溯源图', shared_raw_count: 1 }],
        });
      }
      if (u.startsWith('/api/memory/graph')) {
        return ok({
          mode: 'flow',
          nodes: [
            { id: 'ep_1', node_kind: 'episode', column: 0, label: '设计体系评审' },
            { id: 'raw_1', node_kind: 'raw', column: 1, label: '按钮层级讨论', kind: 'ai_chat' },
            { id: 'mem_1', node_kind: 'memory', column: 2, label: '每个主视图最多保留一个高饱和主按钮', kind: 'preference' },
          ],
          edges: [
            { id: 'e1', src: 'ep_1', dst: 'raw_1', edge_kind: 'in_episode' },
            { id: 'e2', src: 'raw_1', dst: 'mem_1', edge_kind: 'grounded_by' },
          ],
          stats: { total_nodes: 3, total_edges: 2 },
        });
      }
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: {} });
      if (u.startsWith('/api/channels/status')) return ok({ channels: [], im_sessions: [], doctors: {} });
      if (u.startsWith('/api/agents/status')) return ok({ clients: [], connected_count: 1, installed_count: 1 });
      if (u.startsWith('/api/plugins')) return ok({ plugins: [] });
      if (u.startsWith('/api/vault/status')) return ok({ initialized: true, unlocked: false, pending_requests: [], pending_requests_count: 0 });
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
  const tab = doc.getElementById('tab-memory');

  // 1. Memory v2 starts cleanly on 关于我 with merged user_profile (no stacked .ma-profile-strip) and sole Filled CTA '+ 记一条'
  const lensTabs = Array.from(tab.querySelectorAll('.mv2-lens-seg .md-seg-btn')).map((b) => b.textContent.trim());
  const noStackedProfileBanner = !tab.querySelector('.ma-profile-strip');
  const filledTree = Array.from(tab.querySelectorAll('.md-btn--filled')).map((b) => b.textContent.trim());

  // 2. Switch to 活跃项目 -> single-layer borderless 1-line rail + calm Editorial Index Card with collapsed-by-default evidence
  tab.querySelector('[data-ma-action="set-lens"][data-value="projects"]')?.click();
  await new Promise((r) => setTimeout(r, 120));
  const hasCalmRail = Boolean(tab.querySelector('.mv2-rail-list.ma-leaf-list'));
  const selectedLeaf = tab.querySelector('.mv2-rail-item.is-selected');
  const hasEditorialSheet = Boolean(tab.querySelector('.mv2-sheet.ma-sheet')) && !tab.querySelector('.ma-summary-card') && !tab.querySelector('.ma-foot-id');
  const evCollapsedByDefault = !tab.querySelector('.ma-ev-quote');
  tab.querySelector('[data-ma-action="toggle-evidence"]')?.click();
  await new Promise((r) => setTimeout(r, 40));
  const hasFlatSharedRows = Boolean(tab.querySelector('.ma-sheet-section .ma-flat-rows .ma-related-row'));
  const hasEvQuoteRail = Boolean(tab.querySelector('.ma-ev-quote')) && !tab.querySelector('.ma-ev-card');
  const drawerGraphBtn = tab.querySelector('.ma-detail-actions [data-ma-action="open-graph-ego"]');

  // 3. Open right sheet ⋯ overflow menu -> verify archive danger button & copy-artifact item
  tab.querySelector('[data-ma-action="toggle-more-menu"]')?.click();
  const drawerArchiveBtn = tab.querySelector('.ma-more-pop [data-ma-action="archive-item"]');
  const drawerCopyBtn = tab.querySelector('.ma-more-pop [data-ma-action="copy-artifact"]');
  tab.querySelector('[data-ma-action="toggle-more-menu"]')?.click();

  // 4. Open compose drawer -> + 记一条 flips to tonal, 保存并生效 becomes sole filled CTA
  tab.querySelector('[data-ma-action="toggle-compose"]')?.click();
  const filledCompose = Array.from(tab.querySelectorAll('.md-btn--filled')).map((b) => b.textContent.trim());
  tab.querySelector('[data-ma-action="close-compose"]')?.click();

  // 5. Switch to 历史 -> verify Agent redact switch & calm history controls
  tab.querySelector('[data-ma-action="set-lens"][data-value="history"]')?.click();
  await new Promise((r) => setTimeout(r, 80));
  const redactSwitch = tab.querySelector('.mv2-history-bar .md-switch[data-ma-action="toggle-redact"]');
  tab.querySelector('[data-ma-action="set-lens"][data-value="projects"]')?.click();
  await new Promise((r) => setTimeout(r, 80));

  // 6. Open Graph view from right sheet 关系图 button -> single-row 44px toolbar with 聚焦/全局 seg, 连线 ▾ popover, & .md-btn--outlined zoom controls
  tab.querySelector('.ma-detail-actions [data-ma-action="open-graph-ego"]')?.click();
  await new Promise((r) => setTimeout(r, 120));
  const hasGraphSvg = Boolean(tab.querySelector('#maGraphCanvas svg.mg-svg'));
  const graphModeSegCount = tab.querySelectorAll('.mg-toolbar .mg-mode-seg .md-seg-btn').length;
  const hasGraphBanner = Boolean(tab.querySelector('.mg-banner') || tab.querySelector('.mg-hint-txt'));
  tab.querySelector('[data-ma-action="toggle-graph-edge-pop"]')?.click();
  const graphEdgeOptCount = tab.querySelectorAll('.mg-edge-pop .mg-edge-opt').length;
  tab.querySelector('[data-ma-action="toggle-graph-edge-pop"]')?.click();
  const graphZoomOutlined = tab.querySelectorAll('.mg-zoom-group .md-btn--outlined').length;

  console.log(JSON.stringify({
    errs: w.__errs,
    lensTabs,
    noStackedProfileBanner,
    hasCalmRail,
    hasSelectedLeaf: Boolean(selectedLeaf),
    filledTree,
    hasEditorialSheet,
    evCollapsedByDefault,
    hasEvQuoteRail,
    hasRedactSwitch: Boolean(redactSwitch && redactSwitch.getAttribute('role') === 'switch'),
    drawerGraphIsTextBtn: Boolean(drawerGraphBtn?.classList.contains('md-btn--text')),
    drawerArchiveIsDanger: Boolean(drawerArchiveBtn?.classList.contains('md-btn--danger')),
    hasDrawerCopyBtn: Boolean(drawerCopyBtn),
    hasFlatSharedRows,
    filledCompose,
    hasGraphSvg,
    graphModeSegCount,
    hasGraphBanner,
    graphEdgeOptCount,
    graphZoomOutlined,
  }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom_script(tmp_path, "atlas_m3", script)
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"
    assert out["lensTabs"] == ["关于我", "活跃项目", "历史"]
    assert out["noStackedProfileBanner"] is True
    assert out["hasCalmRail"] is True and out["hasSelectedLeaf"] is True
    assert out["filledTree"] == ["+ 记一条"]
    assert out["hasEditorialSheet"] is True
    assert out["evCollapsedByDefault"] is True
    assert out["hasEvQuoteRail"] is True
    assert out["hasRedactSwitch"] is True
    assert out["drawerGraphIsTextBtn"] is True
    assert out["drawerArchiveIsDanger"] is True
    assert out["hasDrawerCopyBtn"] is True
    assert out["hasFlatSharedRows"] is True
    assert out["filledCompose"] == ["保存并生效"]
    assert out["hasGraphSvg"] is True
    assert out["graphModeSegCount"] == 2
    assert out["hasGraphBanner"] is False
    assert out["graphEdgeOptCount"] == 2
    assert out["graphZoomOutlined"] == 3


def test_rec147_channels_agents_plugins_m3_and_reverse_provenance_jsdom(tmp_path: Path) -> None:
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
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.navigator.clipboard = { writeText: async () => {} };
    const now = Date.now();
    win.fetch = async (url) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/agents/status')) {
        return ok({
          connected_count: 1,
          installed_count: 2,
          visibility: { decisions_shareable: 3, memories_shareable: 12, raw_shareable: 80, raw_local_only: 15 },
          dream_status: { due: false, memory_index_lines: 42, memory_index_max_lines: 200, new_pending_episodes: 2 },
          clients: [
            { id: 'cli_a', name: 'CLI Client A', vendor: 'Local', desc: 'Connected agent', installed: true, connected: true, config_path: '~/.config/a.json', restart_hint: '重启生效' },
            { id: 'cli_b', name: 'CLI Client B', vendor: 'Local', desc: 'Detected agent', installed: true, connected: false, config_path: '~/.config/b.json', restart_hint: '重启生效' },
          ],
          tools: [
            { name: 'recall_memory', group: 'read', desc: '按需召回记忆' },
            { name: 'remember', group: 'curate', desc: '写入新记忆' },
          ],
          universal_json: '{"mcpServers":{}}',
          codex_toml: '[mcp]',
        });
      }
      if (u.startsWith('/api/plugins')) {
        return ok({
          plugins: [
            {
              id: 'notes.sample',
              name: '本地笔记连接器',
              version: '1.0.0',
              author: 'Community',
              source_namespace: 'notes.sample',
              description: '同步本地 Markdown 笔记',
              enabled: true,
              default_privacy: 'local_only',
              counts_total: 24,
            },
          ],
          registries: [],
        });
      }
      if (u.startsWith('/api/channels/status')) {
        return ok({
          channels: [
            { source: 'browser', label: '浏览器', collector_name: 'browser', counts: { total: 4 }, is_plugin: false, category: 'core' },
            { source: 'ai_chat', label: 'AI 对话', collector_name: 'ai_chat', counts: { total: 3 }, is_plugin: false, category: 'core' },
            { source: 'voice', label: '语音记录', collector_name: 'voice', counts: { total: 1 }, is_plugin: false, category: 'core' },
          ],
          im_sessions: [],
          doctors: {
            browser: { readable_profiles: 1 },
            audio: { icloud_recordings: [{ metadata_local: 0, metadata_pending_download: 3 }] },
          },
        });
      }
      if (u.startsWith('/api/channels/ai_chat/sessions')) {
        return ok({
          total_sessions: 1,
          total_turns: 2,
          by_provider: { 'CLI A': 1 },
          sessions: [{ session_id: 's1', title: '单层卡片设计讨论', provider: 'CLI A', turn_count: 2, user_turns: 1, last_t_start: now - 10000, privacy_tier: 'shareable', preview: '讨论 M3 规范' }],
        });
      }
      if (u.startsWith('/api/channels/ai_chat/session/')) {
        return ok({
          turns: [
            { id: 'raw_turn_1', role: 'user', provider: 'CLI A', body_text: '请统一为单层卡片', t_start: now - 20000, privacy_tier: 'shareable', derived_count: 2, derived_memory_count: 2 },
          ],
        });
      }
      if (u.startsWith('/api/channels/source/')) {
        return ok({
          total: 1,
          shareable: 1,
          local_only: 0,
          by_kind: { voice_transcript: 1 },
          by_sub: {},
          stats: { total_duration_seconds: 95 },
          items: [
            {
              id: 'raw_voice_1',
              source: 'voice',
              kind: 'voice_transcript',
              title: '站会语音纪要',
              body_text: '明确了本周只交付平台中立与单层卡片重构。',
              t_start: now - 15000,
              duration_seconds: 95,
              privacy_tier: 'shareable',
              derived_count: 1,
              spans: [{ start: 0, text: '第一句纪要' }, { start: 12, text: '第二句纪要' }],
            },
          ],
        });
      }
      if (u.startsWith('/api/v2/md-memory/index')) return { ok: true, status: 200, json: async () => ({ enabled: false }) };
      if (u.startsWith('/api/memory/atlas')) return ok({ memories: [], decisions: [], summary: {}, user_profile: {}, project_profiles: {} });
      if (u.startsWith('/api/memory/graph')) return ok({ mode: 'ego', nodes: [], edges: [], stats: {} });
      if (u.startsWith('/api/memory/provenance/')) return ok({ target: { id: 'raw_voice_1' }, derived_memories: [] });
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: {} });
      if (u.startsWith('/api/vault/status')) return ok({ initialized: true, unlocked: false, pending_requests: [], pending_requests_count: 0 });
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
  await new Promise((r) => setTimeout(r, 240));

  // 1. Agents tab: sole Filled CTA ('测试连接'), isolated danger ('断开'), delegated snippet switch
  const agTab = doc.getElementById('tab-agents');
  const agFilled = Array.from(agTab.querySelectorAll('.md-btn--filled')).map((b) => b.textContent.trim());
  const agDanger = Array.from(agTab.querySelectorAll('.md-btn--danger')).map((b) => b.textContent.trim());
  agTab.querySelector('[data-ag-action="set-snippet-tab"][data-tab="toml"]')?.click();
  const agSnippetAfter = agTab.querySelector('.code-pre')?.textContent?.trim();

  // 2. Plugins tab: .md-seg, .md-chip, .md-switch, detail view with isolated danger '卸载'
  w.switchTab('plugins');
  await new Promise((r) => setTimeout(r, 120));
  const plTab = doc.getElementById('tab-plugins');
  const plHasSeg = Boolean(plTab.querySelector('.md-seg .md-seg-btn'));
  const plHasSwitch = Boolean(plTab.querySelector('.md-switch[data-pl-action="toggle-enabled"]'));
  plTab.querySelector('[data-pl-action="select-detail"][data-plugin-id="notes.sample"]')?.click();
  const plDetailDanger = Array.from(plTab.querySelectorAll('.md-btn--danger')).map((b) => b.textContent.trim());

  // 3. Voice channel: sole Filled sync button, isolated danger delete, .md-switch, reverse provenance badge works
  w.switchTab('channels', 'voice');
  await new Promise((r) => setTimeout(r, 160));
  const chTab = doc.getElementById('tab-channels');
  const chVoiceFilled = Array.from(chTab.querySelectorAll('.md-btn--filled')).map((b) => b.textContent.trim());
  const chVoiceDanger = Array.from(chTab.querySelectorAll('.md-btn--danger')).map((b) => b.textContent.trim());
  const waitingForCloud = chTab.textContent.includes('3 份录音清单待下载');
  const chHasDerivedBadge = Boolean(chTab.querySelector('[data-ch-action="open-memory-focus"][data-event-id="raw_voice_1"]'));

  // Clicking reverse provenance badge jumps straight to Memory Atlas focus
  chTab.querySelector('[data-ch-action="open-memory-focus"][data-event-id="raw_voice_1"]')?.click();
  await new Promise((r) => setTimeout(r, 80));
  const tabAfterDerivedClick = w.eval('STATE.tab');

  console.log(JSON.stringify({
    errs: w.__errs,
    agFilled,
    agDanger,
    agSnippetAfter,
    plHasSeg,
    plHasSwitch,
    plDetailDanger,
    chVoiceFilled,
    chVoiceDanger,
    waitingForCloud,
    chHasDerivedBadge,
    tabAfterDerivedClick,
  }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom_script(tmp_path, "channels_agents_m3", script)
    assert out["waitingForCloud"]
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"
    assert out["agFilled"] == ["测试连接"]
    assert out["agDanger"] == ["断开"]
    assert out["agSnippetAfter"] == "[mcp]"
    assert out["plHasSeg"] is True and out["plHasSwitch"] is True
    assert out["plDetailDanger"] == ["卸载"]
    assert out["chVoiceFilled"] == ["同步"]
    assert out["chVoiceDanger"] == ["删除"]
    assert out["chHasDerivedBadge"] is True
    assert out["tabAfterDerivedClick"] == "memory"


def test_rec147_sidebar_top5_projects_cap_and_expand_jsdom(tmp_path: Path) -> None:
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
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.fetch = async (url) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/debug/overview')) {
        return ok({
          projects: [
            { project: 'ev-only-1', event_count: 500 },
            { project: 'ev-only-2', event_count: 420 },
            { project: 'ev-only-3', event_count: 300 },
            { project: 'ev-only-4', event_count: 250 },
            { project: 'ev-only-5', event_count: 200 },
            { project: 'ev-only-6', event_count: 150 },
            { project: 'profiled-beta', event_count: 40 },
            { project: 'profiled-alpha', event_count: 30 },
          ],
        });
      }
      if (u.startsWith('/api/v2/md-memory/index')) return { ok: true, status: 200, json: async () => ({ enabled: false }) };
      if (u.startsWith('/api/memory/atlas')) {
        return ok({
          user_profile: {},
          project_profiles: { 'profiled-alpha': { summary: 'Alpha' }, 'profiled-beta': { summary: 'Beta' } },
          memories: [
            { id: 'm1', project: 'profiled-alpha', kind: 'fact', title: 'A1', body: 'B' },
            { id: 'm2', project: 'profiled-alpha', kind: 'fact', title: 'A2', body: 'B' },
            { id: 'm3', project: 'profiled-beta', kind: 'fact', title: 'B1', body: 'B' },
            { id: 'm4', project: 'curated-1', kind: 'fact', title: 'C1', body: 'B' },
            { id: 'm5', project: 'curated-2', kind: 'fact', title: 'C2', body: 'B' },
            { id: 'm6', project: 'curated-3', kind: 'fact', title: 'C3', body: 'B' },
            { id: 'm7', project: 'curated-4', kind: 'fact', title: 'C4', body: 'B' },
            { id: 'm8', project: 'curated-5', kind: 'fact', title: 'C5', body: 'B' },
            { id: 'm9', project: 'curated-6', kind: 'fact', title: 'C6', body: 'B' },
          ],
          decisions: [],
          summary: { active_memories: 9, active_decisions: 0 },
        });
      }
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: {} });
      if (u.startsWith('/api/channels/status')) return ok({ channels: [], im_sessions: [], doctors: {} });
      if (u.startsWith('/api/agents/status')) return ok({ clients: [], connected_count: 1, installed_count: 1 });
      if (u.startsWith('/api/plugins')) return ok({ plugins: [] });
      if (u.startsWith('/api/vault/status')) return ok({ initialized: true, unlocked: false, pending_requests: [], pending_requests_count: 0 });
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
  w.renderSidebar();

  const collapsedList = Array.from(doc.querySelectorAll('.sb-proj-item')).map((b) => b.dataset.project);
  const moreBtn0 = doc.querySelector('.sb-proj-more');
  const moreText0 = moreBtn0?.textContent?.trim();
  const moreExp0 = moreBtn0?.getAttribute('aria-expanded');

  // Expand all projects
  moreBtn0?.click();
  const expandedList = Array.from(doc.querySelectorAll('.sb-proj-item')).map((b) => b.dataset.project);
  const moreText1 = doc.querySelector('.sb-proj-more')?.textContent?.trim();
  const moreExp1 = doc.querySelector('.sb-proj-more')?.getAttribute('aria-expanded');

  // Select the 8th curated project ('curated-6'), then collapse -> active project stays visible in collapsed cap of 5
  doc.querySelector('.sb-proj-item[data-project="curated-6"]')?.click();
  doc.querySelector('.sb-proj-more')?.click();
  const collapsedWithActive = Array.from(doc.querySelectorAll('.sb-proj-item')).map((b) => b.dataset.project);

  console.log(JSON.stringify({
    errs: w.__errs,
    collapsedList,
    moreText0,
    moreExp0,
    expandedCount: expandedList.length,
    expandedList,
    moreText1,
    moreExp1,
    collapsedWithActive,
  }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom_script(tmp_path, "sidebar_top5", script)
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"
    assert len(out["collapsedList"]) == 5
    assert out["collapsedList"][:2] == ["profiled-alpha", "profiled-beta"], f"Expected profiled/memory projects first, got {out['collapsedList']}"
    assert out["moreText0"] == "展开全部项目 (8)" and out["moreExp0"] == "false"
    assert out["expandedCount"] == 8
    assert not any(p.startswith("ev-only-") for p in out["expandedList"]), "Raw uncurated event slugs must not leak into sidebar"
    assert out["moreText1"] == "收起项目" and out["moreExp1"] == "true"
    assert len(out["collapsedWithActive"]) == 5
    assert "curated-6" in out["collapsedWithActive"]


def test_rec181_agents_memory_consumption_guide_jsdom(tmp_path: Path) -> None:
    """REC-181: Verify collapsible single-layer 3-step memory consumption guide in Agents Studio."""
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
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.navigator.clipboard = { writeText: async () => {} };
    win.fetch = async (url) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/agents/status')) {
        return ok({
          connected_count: 1,
          installed_count: 2,
          visibility: { decisions_shareable: 11, memories_shareable: 16, raw_shareable: 142641, raw_local_only: 32970 },
          dream_status: { due: false, memory_index_lines: 86, memory_index_max_lines: 200 },
          clients: [],
          tools: [],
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
  await new Promise((r) => setTimeout(r, 220));

  const tab = doc.getElementById('tab-agents');
  // REC-258: out-of-scope memory KPIs removed & help drawer collapsed behind header `? 工作原理` by default
  const noOutOfScopeKpis = !tab.querySelector('.agent-stat-grid');
  const toggleBtn0 = tab.querySelector('[data-ag-action="toggle-how"]');
  const exp0 = toggleBtn0?.getAttribute('aria-expanded');
  const initialHasGrid = Boolean(tab.querySelector('.ag-how-grid'));

  // 1 click on header `? 工作原理` expands `.ag-how-card` and persists '0' in localStorage
  toggleBtn0?.click();
  const expandedHasGrid = Boolean(tab.querySelector('.ag-how-grid'));
  const exp1 = tab.querySelector('[data-ag-action="toggle-how"]')?.getAttribute('aria-expanded');
  const lsExpanded = w.localStorage.getItem('rm_agents_how_collapsed');
  const stepTitles = Array.from(tab.querySelectorAll('.ag-how-step-title')).map((el) => el.textContent.trim());
  const howCardNow = tab.querySelector('.ag-how-card');
  const howText = howCardNow ? howCardNow.textContent : '';
  const howHtml = howCardNow ? howCardNow.innerHTML : '';

  // Collapse again via delegated action and verify localStorage persistence ('1')
  tab.querySelector('[data-ag-action="toggle-how"]')?.click();
  const reCollapsedHasGrid = Boolean(tab.querySelector('.ag-how-grid'));
  const lsCollapsed = w.localStorage.getItem('rm_agents_how_collapsed');

  console.log(JSON.stringify({
    errs: w.__errs,
    noOutOfScopeKpis,
    stepTitles,
    howText,
    hasInlineHandlers: /\bon(?:click|change|input|keydown)\s*=/i.test(howHtml),
    hasNestedCards: Boolean(howCardNow && howCardNow.querySelector('.md-surface-card, .ap-sub-block')),
    exp0,
    initialHasGrid,
    expandedHasGrid,
    exp1,
    lsExpanded,
    reCollapsedHasGrid,
    lsCollapsed,
  }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom_script(tmp_path, "agents_how_guide", script)
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"
    assert out["noOutOfScopeKpis"] is True
    assert out["stepTitles"] == ["开场先带轻量目录", "聊到相关再按需深查", "边聊边记，严守私密边界"]
    assert "AI 如何按需使用你的记忆" in out["howText"]
    assert "不塞爆上下文，仅按需读取并严守私密边界" in out["howText"]
    for jargon in ("JIT", "L0", "L1", "L2", "L3", "MCP", "SessionStart", "Hook", "MEMORY.md", "LaunchAgent", "AutoDream", "Runner"):
        assert jargon not in out["howText"], f"Forbidden jargon {jargon!r} in .ag-how-card"
    assert out["hasInlineHandlers"] is False
    assert out["hasNestedCards"] is False
    assert out["exp0"] == "false" and out["initialHasGrid"] is False
    assert out["expandedHasGrid"] is True and out["exp1"] == "true" and out["lsExpanded"] == "0"
    assert out["reCollapsedHasGrid"] is False and out["lsCollapsed"] == "1"


def test_rec190_plugin_workbench_sha256_telemetry_alerts_and_settings_jsdom(tmp_path: Path) -> None:
    """REC-190: Verify honest SHA-256 badges & expected_sha256 POST, action error toasts, last_run, broken_plugins/registry errors, and select/text dynamic settings."""
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const data = JSON.parse(fs.readFileSync(process.argv[1], 'utf-8'));

const dom = new JSDOM(data.html, {
  url: 'http://127.0.0.1:8765/#plugins',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.__errs = [];
    win.__toasts = [];
    win.__installPosts = [];
    win.__configPosts = [];
    win.__actionResp = { ok: false, status: 'auth_required', notes: ['CLI token expired'] };
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.navigator.clipboard = { writeText: async () => {} };
    const now = Date.now();
    win.fetch = async (url, opts) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      const fail = (status, obj) => ({ ok: false, status, json: async () => obj });
      if (u.startsWith('/api/plugins/install/url')) {
        win.__installPosts.push(JSON.parse(String((opts && opts.body) || '{}')));
        return ok({ ok: true, plugin: { id: 'uninstalled-demo', name: '演示社区连接器' } });
      }
      if (u.includes('/action/')) {
        return ok(win.__actionResp);
      }
      if (u.includes('/config') && opts && opts.method === 'POST') {
        win.__configPosts.push(JSON.parse(String(opts.body || '{}')));
        return ok({ ok: true });
      }
      // This fixture covers independent registry plugins on a Hub with a healthy catalog.
      if (u === '/api/plugins/bundled') return ok({ items: [] });
      if (u.startsWith('/api/plugins/registries/catalog')) {
        if (u.includes('bad.example')) {
          return fail(502, { detail: 'Upstream registry unreachable' });
        }
        return ok({
          name: 'Community Registry',
          plugins: [
            {
              id: 'uninstalled-demo',
              name: '未安装演示连接器',
              version: '1.2.0',
              author: 'Community',
              source_namespace: 'docs.uninstalled',
              description: '仅在目录中的连接器',
              download_url: 'https://registry.example/uninstalled-demo.rmplugin',
              sha256: 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
            },
            {
              id: 'verified-demo',
              name: '已校验连接器',
              version: '1.0.0',
              author: 'Community',
              source_namespace: 'docs.verified',
              description: 'SHA-256 完全匹配',
              download_url: 'https://registry.example/verified-demo.rmplugin',
              sha256: 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',
            },
            {
              id: 'mismatch-demo',
              name: '待校验连接器',
              version: '1.1.0',
              author: 'Community',
              source_namespace: 'docs.mismatch',
              description: '目录摘要与本地不一致',
              download_url: 'https://registry.example/mismatch-demo.rmplugin',
              sha256: 'cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc',
            },
          ],
        });
      }
      if (u.startsWith('/api/plugins')) {
        return ok({
          plugins: [
            {
              id: 'verified-demo',
              name: '已校验连接器',
              version: '1.0.0',
              author: 'Community',
              source_namespace: 'docs.verified',
              description: '本地已安装且摘要匹配',
              enabled: true,
              default_privacy: 'local_only',
              sha256: 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',
              sha256_verified: true,
              counts: { total: 12 },
              actions: [{ id: 'sync', label: '立即同步' }],
              last_run: { at_ms: now - 60000, ok: true, status: 'ok', created: 4, notes: [] },
            },
            {
              id: 'mismatch-demo',
              name: '待校验连接器',
              version: '1.0.0',
              author: 'Community',
              source_namespace: 'docs.mismatch',
              description: '存在旧摘要或失败记录',
              enabled: true,
              default_privacy: 'local_only',
              sha256: 'dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd',
              counts: { total: 0 },
              actions: [{ id: 'sync', label: '立即同步' }],
              last_run: { at_ms: now - 120000, ok: false, status: 'auth_required', created: 0, notes: ['需要先完成账号授权'] },
            },
          ],
          broken_plugins: [
            { id: 'corrupt-plug', error: 'Invalid manifest JSON syntax' },
          ],
          registries: [
            { name: 'Main Catalog', url: 'https://registry.example/registry.json' },
            { name: 'Broken Mirror', url: 'https://bad.example/registry.json' },
          ],
        });
      }
      if (u.startsWith('/api/channels/status')) {
        return ok({
          channels: [
            {
              source: 'docs.verified',
              plugin_id: 'verified-demo',
              product_name: '已校验连接器',
              label: '已校验连接器',
              is_plugin: true,
              counts: { total: 12 },
              settings_schema: [
                {
                  key: 'privacy_mode',
                  type: 'select',
                  label: '同步隐私边界',
                  default: 'local_only',
                  options: [
                    { value: 'local_only', label: '仅本机' },
                    { value: 'shareable', label: 'Agent 可见' },
                  ],
                },
                {
                  key: 'sync_format',
                  type: 'select',
                  label: '同步格式',
                  default: 'plain',
                  options: [
                    {value:'plain',label:'纯文本'},
                    {value:'markdown',label:'Markdown'},
                  ],
                },
                {
                  key: 'note_template',
                  type: 'text',
                  label: '正文模板',
                  default: 'line1\nline2',
                },
                {
                  key: 'legacy_lines',
                  type: 'text',
                  label: '多行目录列表',
                  default: ['dir-a', 'dir-b'],
                },
              ],
              config: { privacy_mode: 'local_only', note_template: 'line1\nline2', legacy_lines: ['dir-a', 'dir-b'] },
            },
          ],
          im_sessions: [],
          doctors: {},
        });
      }
      if (u.startsWith('/api/agents/status')) return ok({ clients: [], connected_count: 0, installed_count: 0 });
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: {} });
      if (u.startsWith('/api/v2/md-memory/index')) return { ok: true, status: 200, json: async () => ({ enabled: false }) };
      if (u.startsWith('/api/memory/atlas')) return ok({ memories: [], decisions: [], summary: {}, user_profile: {}, project_profiles: {} });
      if (u.startsWith('/api/vault/status')) return ok({ initialized: true, unlocked: false, pending_requests: [], pending_requests_count: 0 });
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
  const origShowToast = w.showToast;
  w.showToast = (msg) => {
    w.__toasts.push(String(msg || ''));
    if (typeof origShowToast === 'function') origShowToast(msg);
  };

  const plTab = doc.getElementById('tab-plugins');
  const marketText = plTab.textContent || '';
  const hasBrokenBanner = marketText.includes('corrupt-plug') && marketText.includes('Invalid manifest JSON syntax');
  const hasRegistryErrBanner = marketText.includes('Upstream registry unreachable');
  const cardHasLastRunOk = marketText.includes('正常（+4）');
  const cardHasLastRunWarn = marketText.includes('需登录授权') && marketText.includes('需要先完成账号授权');

  // 1. Uninstalled catalog entry: honest neutral badge + expected_sha256 POST
  plTab.querySelector('[data-pl-action="select-detail"][data-plugin-id="uninstalled-demo"]')?.click();
  const uninstalledDetailText = plTab.textContent || '';
  plTab.querySelector('[data-pl-action="install-plugin-url"]')?.click();
  await new Promise((r) => setTimeout(r, 80));

  // 2. Installed verified plugin: shows ✓ SHA-256 已校验
  plTab.querySelector('[data-pl-action="close-detail"]')?.click();
  plTab.querySelector('[data-pl-action="select-detail"][data-plugin-id="verified-demo"]')?.click();
  const verifiedDetailText = plTab.textContent || '';

  // 3. Installed mismatched plugin: does NOT show ✓ SHA-256 已校验, shows last_run warning strip
  plTab.querySelector('[data-pl-action="close-detail"]')?.click();
  plTab.querySelector('[data-pl-action="select-detail"][data-plugin-id="mismatch-demo"]')?.click();
  const mismatchDetailText = plTab.textContent || '';

  // 4. runPluginAction honest feedback (non-ok -> surfaces status & notes, never "执行完成"; ok -> created count)
  w.__toasts = [];
  w.__actionResp = { ok: false, status: 'auth_required', notes: ['CLI token expired'] };
  await w.runPluginAction('verified-demo', 'sync', '立即同步');
  const failedToasts = [...w.__toasts];

  w.__toasts = [];
  w.__actionResp = { ok: false, status: 'not_configured', notes: ['选择要同步的文件夹'] };
  await w.runPluginAction('verified-demo', 'sync', '立即同步');
  const setupToasts = [...w.__toasts];

  w.__toasts = [];
  w.__actionResp = { ok: true, status: 'ok', ingest: { created: 3 }, notes: [] };
  await w.runPluginAction('verified-demo', 'sync', '立即同步');
  const okToasts = [...w.__toasts];

  // 5. Dynamic settings drawer in channels.js: <select> rendering + scalar text vs legacy array text
  const chData = w.eval('STATE.channels.channels[0]');
  const chTab = doc.getElementById('tab-channels');
  chTab.innerHTML = w.renderPluginSettingsDrawer(chData);
  const selEl = chTab.querySelector('select.pl-cfg-select[data-plkey="sync_format"][data-pltype="select"]');
  const selOpts = selEl ? Array.from(selEl.options).map((o) => ({ value: o.value, label: o.textContent, selected: o.selected })) : [];
  const scalarTa = chTab.querySelector('textarea[data-plkey="note_template"]');
  const arrayTa = chTab.querySelector('textarea[data-plkey="legacy_lines"]');
  if (selEl) selEl.value = 'markdown';
  if (scalarTa) scalarTa.value = 'alpha\nbeta';
  if (arrayTa) arrayTa.value = 'x\ny\n';
  await w.savePluginDynamicConfig('verified-demo');

  console.log(JSON.stringify({
    errs: w.__errs,
    retiredFieldHidden: !chTab.querySelector('[data-plkey="privacy_mode"]'),
    hasBrokenBanner,
    hasRegistryErrBanner,
    cardHasLastRunOk,
    cardHasLastRunWarn,
    uninstalledHasDigestTag: uninstalledDetailText.includes('含 SHA-256 摘要'),
    uninstalledFalselyVerified: uninstalledDetailText.includes('SHA-256 校验通过') || uninstalledDetailText.includes('SHA-256 已校验'),
    installPosts: w.__installPosts,
    verifiedHasVerifiedTag: verifiedDetailText.includes('✓ SHA-256 已校验'),
    mismatchFalselyVerified: mismatchDetailText.includes('SHA-256 已校验') || mismatchDetailText.includes('SHA-256 校验通过'),
    mismatchHasWarnStrip: Boolean(plTab.querySelector('.pl-warn-strip')),
    failedToasts,
    setupToasts,
    okToasts,
    selOpts,
    scalarHasArrayAttr: Boolean(scalarTa && scalarTa.getAttribute('data-pl-array') === '1'),
    arrayHasArrayAttr: Boolean(arrayTa && arrayTa.getAttribute('data-pl-array') === '1'),
    configPosts: w.__configPosts,
  }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom_script(tmp_path, "rec190_plugin_ui", script)
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"
    assert out["hasBrokenBanner"] is True
    assert out["hasRegistryErrBanner"] is True
    assert out["cardHasLastRunOk"] is True
    assert out["cardHasLastRunWarn"] is True
    assert out["uninstalledHasDigestTag"] is True
    assert out["uninstalledFalselyVerified"] is False
    assert out["installPosts"] == [
        {
            "url": "https://registry.example/uninstalled-demo.rmplugin",
            "expected_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        }
    ]
    assert out["verifiedHasVerifiedTag"] is True
    assert out["mismatchFalselyVerified"] is False
    assert out["mismatchHasWarnStrip"] is True
    assert any("需登录授权" in t and "CLI token expired" in t for t in out["failedToasts"])
    assert not any("执行完成" in t for t in out["failedToasts"])
    assert any("需完成连接器设置" in t and "选择要同步的文件夹" in t for t in out["setupToasts"])
    assert not any("执行完成" in t for t in out["setupToasts"])
    assert any("新增 3 条" in t for t in out["okToasts"])
    assert out["retiredFieldHidden"] is True
    assert out["selOpts"] == [
        {"value": "plain", "label": "纯文本", "selected": True},
        {"value": "markdown", "label": "Markdown", "selected": False},
    ]
    assert out["scalarHasArrayAttr"] is False
    assert out["arrayHasArrayAttr"] is True
    assert out["configPosts"] == [
        {
            "config": {
                "sync_format": "markdown",
                "note_template": "alpha\nbeta",
                "legacy_lines": ["x", "y"],
            }
        }
    ]


def test_ui_walkthrough_agents_vault_channels_plugins_profiles_jsdom(tmp_path: Path) -> None:
    """Verify UI walkthrough fixes across Agents, Vault, Browser/AI Chat channels, Plugins, Profiles, and CmdK."""
    css = _CSS_PATH.read_text(encoding="utf-8")
    prof_code_css = _extract_rule_block(css, ".prof-card code, .ev-sample code")
    assert "overflow-wrap: anywhere" in prof_code_css and "word-break: normal" in prof_code_css
    assert "word-break: break-all" not in prof_code_css

    setup_step_css = _extract_rule_block(css, ".setup-step")
    assert "background: transparent" in setup_step_css and "border-top: 1px solid var(--line)" in setup_step_css
    assert "border-radius: 0" in setup_step_css

    browser_strip_css = _extract_rule_block(css, ".browser-filter-strip")
    assert "flex-wrap: nowrap" in browser_strip_css

    ai_pre_css = _extract_rule_block(css, ".ai-turn .md-prose pre")
    assert "overflow-x: auto" in ai_pre_css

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
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.navigator.clipboard = { writeText: async () => {} };
    const now = Date.now();
    win.fetch = async (url) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/agents/status')) {
        return ok({
          connected_count: 1,
          installed_count: 2,
          visibility: { decisions_shareable: 3, memories_shareable: 12, raw_shareable: 80, raw_local_only: 15 },
          dream_status: {
            due: true,
            memory_index_lines: 42,
            memory_index_max_lines: 200,
            new_pending_episodes: 7,
            reasons: ['待整理情景已达巩固阈值 (≥5)'],
          },
          clients: [
            {
              id: 'cli_a',
              name: 'CLI Client A',
              vendor: 'Local',
              desc: 'Connected desktop coding client',
              installed: true,
              connected: true,
              up_to_date: true,
              config_path: '~/.config/client-a/settings.json',
              restart_hint: '重启生效',
              layers: {
                mcp: { profile: 'compact' },
                rule: { supported: true, installed: true, up_to_date: true },
                hook: { supported: true, installed: true, up_to_date: true },
              },
            },
            {
              id: 'cli_b',
              name: 'CLI Client B',
              vendor: 'Local',
              desc: 'Not connected yet',
              installed: true,
              connected: false,
              config_path: '~/.config/client-b/settings.json',
              restart_hint: '一键接入后重启',
              layers: { hook: { supported: true, installed: false } },
            },
          ],
          tools: [],
        });
      }
      if (u.startsWith('/api/vault/status')) {
        return ok({
          initialized: true,
          unlocked: true,
          owner_session_valid: true,
          blind_settings: { blind_approval_mode: 'natural_language' },
          extension_pairing: { paired: false, pending: [] },
          pending_requests: [],
          pending_requests_count: 0,
          subjects: [
            { subject_id: 'self' },
            { subject_id: 'company:acme' },
            { subject_id: 'partner:alex' },
          ],
          records: [
            { id: 'rec1', kind: 'person_profile', subject_id: 'self', label: '本人档案', field_catalog: [] },
            { id: 'rec2', kind: 'company_entity', subject_id: 'company:acme', label: '公司档案', field_catalog: [] },
          ],
        });
      }
      if (u.startsWith('/api/vault/autofill/')) return ok({ basic_fields: {}, tier_policy: {} });
      if (u.startsWith('/api/vault/audit')) {
        return ok({ audit: [{ action: 'read', detail: '读取基础资料', actor: 'agent', created_at: now }] });
      }
      if (u.startsWith('/api/plugins')) {
        return ok({
          plugins: [
            {
              id: 'notes.sample',
              name: '社区笔记',
              version: '1.0.0',
              author: 'Community',
              source_namespace: 'notes.sample',
              description: '同步笔记并默认 local_only 保存于本机。',
              enabled: true,
              default_privacy: 'local_only',
              counts: { total: 10 },
            },
          ],
          registries: [{ name: 'Main Catalog', url: 'https://registry.example/registry.json' }],
        });
      }
      if (u.startsWith('/api/channels/status')) {
        return ok({
          browser_ext_dist_path: '/opt/rawmemory/extensions/browser/dist',
          browser_breakdown: { mv3_connected: false, by_kind: { page_visit: 12 } },
          browser_config: { blocked_domains: [], local_only_domains: [], sync_bookmarks: true, sync_search_queries: true },
          channels: [
            { source: 'browser', label: '浏览器', collector_name: 'browser', counts: { total: 12 }, is_plugin: false, category: 'core' },
            { source: 'ai_chat', label: 'AI 对话', collector_name: 'ai_chat', counts: { total: 5 }, is_plugin: false, category: 'core' },
          ],
          im_sessions: [],
          doctors: { browser: { profiles: [] } },
        });
      }
      if (u.startsWith('/api/channels/browser/objects')) {
        return ok({items: [], next_cursor: null, quality: {hidden_objects: 12}});
      }
      if (u.startsWith('/api/channels/source/browser')) {
        return ok({
          total: 12,
          shareable: 12,
          local_only: 0,
          by_kind: { page_visit: 12 },
          by_sub: { Chrome: 8, Safari: 4 },
          stats: {
            top_domains: [
              { domain: 'd1.example', count: 10 },
              { domain: 'd2.example', count: 9 },
              { domain: 'd3.example', count: 8 },
              { domain: 'd4.example', count: 7 },
              { domain: 'd5.example', count: 6 },
              { domain: 'd6.example', count: 5 },
              { domain: 'd7.example', count: 4 },
              { domain: 'd8.example', count: 3 },
            ],
          },
          items: [],
        });
      }
      if (u.startsWith('/api/channels/ai_chat/sessions')) {
        return ok({
          total_sessions: 1,
          total_turns: 2,
          by_provider: { 'CLI A': 1 },
          sessions: [
            {
              session_id: 's1',
              title: '修复 `workbench.css` 和 `debug.js` 换行',
              provider: 'CLI A',
              turn_count: 2,
              user_turns: 1,
              last_t_start: now - 10000,
              privacy_tier: 'shareable',
              preview: '测试预览',
            },
          ],
        });
      }
      if (u.startsWith('/api/channels/ai_chat/session/')) {
        return ok({
          turns: [{ id: 't1', role: 'assistant', provider: 'CLI A', body_text: '```bash\nvery_long_command_line\n```', t_start: now - 5000, privacy_tier: 'shareable' }],
        });
      }
      if (u.startsWith('/api/debug/overview')) {
        return ok({
          projects: [],
          project_profiles: [
            {
              project: 'alpha-proj',
              display_name: 'Alpha Project',
              summary: 'Main workspace profile',
              domains: ['alpha.example.com'],
              repos: ['org/alpha'],
              status_pointers: [
                { label: 'P1', how_to_check: 'check 1' },
                { label: 'P2', how_to_check: 'check 2' },
                { label: 'P3', how_to_check: 'check 3' },
                { label: 'P4', how_to_check: 'check 4' },
                { label: 'P5', how_to_check: 'check 5' },
              ],
              tech_notes: ['N1', 'N2', 'N3', 'N4'],
            },
          ],
        });
      }
      if (u.startsWith('/api/v2/md-memory/index')) return { ok: true, status: 200, json: async () => ({ enabled: false }) };
      if (u.startsWith('/api/memory/atlas')) return ok({ memories: [], decisions: [], summary: {}, user_profile: {}, project_profiles: {} });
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
  await new Promise((r) => setTimeout(r, 240));

  // 1. Agents checks (REC-258): out-of-scope dream card removed from hero, default-collapsed client details, expandable details
  const agTab = doc.getElementById('tab-agents');
  const agText = agTab.textContent || '';
  const agNoOutOfScopeDream = !agText.includes('记忆整理状态') && !agText.includes('巩固阈值');
  const agInitialClientDetails = agTab.querySelectorAll('.ag-client-detail').length;
  const agInitialHasTechPills = agText.includes('MCP · compact') || agText.includes('SessionStart Hook') || agText.includes('待装 Hook');
  agTab.querySelector('[data-ag-action="toggle-client-detail"][data-client-id="cli_a"]')?.click();
  const agExpandedClientDetails = agTab.querySelectorAll('.ag-client-detail').length;

  // 2. Vault checks: mutual exclusion (+ 添加 vs 使用记录), explicit field labels, humanized subject pills
  w.switchTab('vault');
  await new Promise((r) => setTimeout(r, 160));
  const vTab = doc.getElementById('tab-vault');
  const vSubjLabels = Array.from(vTab.querySelectorAll('[data-action="select-vault-subject"]')).map((b) => b.textContent.trim());
  vTab.querySelector('[data-v-action="toggle-form"]')?.click();
  const vFormOpen = Boolean(vTab.querySelector('.vault-form-card'));
  const vFieldLabelsCount = vTab.querySelectorAll('.vault-form-card label.v-field-lbl').length;
  const vTextareaRows = Array.from(vTab.querySelectorAll('.vault-form-card textarea')).map((t) => t.getAttribute('rows'));
  // Click 使用记录 -> MUST close + 添加 form
  vTab.querySelector('[data-v-action="load-audit"]')?.click();
  await new Promise((r) => setTimeout(r, 120));
  const vFormClosedWhenAuditOpen = !vTab.querySelector('.vault-form-card') && vTab.textContent.includes('使用记录（1）');
  // Click + 添加 -> MUST close 使用记录
  vTab.querySelector('[data-v-action="toggle-form"]')?.click();
  const vAuditClosedWhenFormOpen = Boolean(vTab.querySelector('.vault-form-card')) && !vTab.textContent.includes('使用记录（1）');

  // 3. Browser domain cap <= 6 & MV3 flat setup steps without inline onclick
  w.switchTab('channels', 'browser');
  await new Promise((r) => setTimeout(r, 160));
  const chTab = doc.getElementById('tab-channels');
  // The default owner view is clean. Domain chips belong to raw inspection.
  const cleanDefault = Boolean(chTab.querySelector('[data-ch-action="browser-objects"][aria-pressed="true"]'))
    && chTab.textContent.includes('默认隐藏 12 项');
  chTab.querySelector('[data-ch-action="browser-raw"]').click();
  await new Promise((r) => setTimeout(r, 100));
  const browserDomainChipCount = chTab.querySelectorAll('.browser-filter-strip [data-action="filter-domain"]').length;
  chTab.querySelector('[data-ch-action="open-config"]')?.click();
  const mv3StepCount = chTab.querySelectorAll('.setup-steps .setup-step').length;
  const mv3GuideHtml = chTab.innerHTML;
  const mv3HasInlineHandlers = /\bonclick\s*=/i.test(mv3GuideHtml);
  const mv3HasRawLocalOnly = chTab.textContent.includes('local_only');
  chTab.querySelector('[data-ch-action="close-config"]')?.click();

  // 4. AI Chat channel: backticks stripped from title & compact mid-head
  w.switchTab('channels', 'ai_chat');
  await new Promise((r) => setTimeout(r, 160));
  const aiCompactHead = Boolean(chTab.querySelector('.mid-head.mid-head--compact'));
  const aiTitleText = chTab.querySelector('.detail-head')?.textContent || '';
  const aiTitleClean = aiTitleText.includes('修复 workbench.css 和 debug.js 换行') && !aiTitleText.includes('`');

  const cliInput = {id:'standalone', role:'user', actor:'unknown', provider:'antigravity-cli',
    privacy_tier:'local_only', body_text:'A draft', t_start:Date.now()};
  w.eval("STATE.aiSessionsData.sessions[0].provider = 'antigravity-cli'; STATE.aiSelectedSessionId = 's1'");
  w.eval("STATE.aiSessionTurns = [" + JSON.stringify(cliInput) + "]");
  const cliView = doc.createElement('div');
  cliView.innerHTML = w.renderAIChatWorkspace({counts:{total:1}});
  const inputLabel = cliView.querySelector('.ai-turn-who')?.firstElementChild?.textContent || '';
  let cliCopy = '';
  w.copyTextVal = value => { cliCopy = value; };
  w.copyAIChatThreadForAgent('Sample');
  const protectedCliSkipped = !cliCopy;
  w.eval("STATE.aiSessionTurns[0].privacy_tier = 'shareable'");
  w.copyAIChatThreadForAgent('Sample');
  const cliUnknown = protectedCliSkipped && inputLabel === '命令行输入' && cliView.textContent.includes('可能来自脚本')
    && cliCopy.includes('### 命令行输入') && !cliCopy.includes('### 我');

  // 5. Plugins market: community card has direct 设置 button, local_only cleaned, manual drawer structured
  w.switchTab('plugins');
  await new Promise((r) => setTimeout(r, 160));
  const plTab = doc.getElementById('tab-plugins');
  const plNotesCard = plTab.querySelector('.market-card [data-pl-action="open-channel"][data-namespace="notes.sample"]')?.closest('.market-card');
  const plCardDescText = plNotesCard?.querySelector('.pl-card-desc')?.textContent || '';
  const plDescCleaned = plCardDescText.includes('同步笔记') && !/仅本机|local_only|旧版受限记录/.test(plCardDescText);
  const plCommunitySettingsBtn = Boolean(
    plTab.querySelector('.market-card [data-pl-action="open-channel"][data-namespace="notes.sample"][data-open-config="1"]')
  );
  plTab.querySelector('[data-pl-action="toggle-manual"]')?.click();
  const plHasManualSecs = plTab.querySelectorAll('.pl-manual-drawer .pl-manual-sec').length === 2;
  const plHasRegRow = Boolean(plTab.querySelector('.pl-manual-drawer .pl-reg-row'));

  // 6. Profiles: clamped to 3 items with working 展开更多 toggle
  w.switchTab('profiles');
  await new Promise((r) => setTimeout(r, 120));
  const profTab = doc.getElementById('tab-profiles');
  const ptrsCollapsed = profTab.querySelectorAll('.prof-sec')[0]?.querySelectorAll('li').length || 0;
  const notesCollapsed = profTab.querySelectorAll('.prof-sec')[1]?.querySelectorAll('li').length || 0;
  profTab.querySelector('[data-prof-action="toggle-list"][data-prof-key="alpha-proj:ptrs"]')?.click();
  const ptrsExpanded = profTab.querySelectorAll('.prof-sec')[0]?.querySelectorAll('li').length || 0;

  // 7. CmdK calls formatReadableTitle when present
  w.formatReadableTitle = (raw, body) => raw === 'raw_snake_title' ? '人性化标题' : raw;
  w.eval("STATE.cmdkItems = [{ title: 'raw_snake_title', body: '正文', kind: '决策', group: '记忆', subtitle: 'alpha', privacy_tier: 'shareable', t_ms: Date.now() }]; STATE.cmdkSelectedIdx = 0; renderCmdK();");
  const cmdkText = doc.getElementById('cmdkBody')?.textContent || '';
  const cmdkHumanized = cmdkText.includes('人性化标题') && !cmdkText.includes('raw_snake_title');

  console.log(JSON.stringify({
    errs: w.__errs,
    agNoOutOfScopeDream,
    agInitialClientDetails,
    agInitialHasTechPills,
    agExpandedClientDetails,
    vSubjLabels,
    vFormOpen,
    vFieldLabelsCount,
    vTextareaRows,
    vFormClosedWhenAuditOpen,
    vAuditClosedWhenFormOpen,
    cleanDefault, browserDomainChipCount,
    mv3StepCount,
    mv3HasInlineHandlers,
    mv3HasRawLocalOnly,
    aiCompactHead,
    aiTitleClean,
    cliUnknown,
    plDescCleaned,
    plCommunitySettingsBtn,
    plHasManualSecs,
    plHasRegRow,
    ptrsCollapsed,
    notesCollapsed,
    ptrsExpanded,
    cmdkHumanized,
  }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom_script(tmp_path, "ui_walkthrough_issue2", script)
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"
    assert out["agNoOutOfScopeDream"] is True
    assert out["agInitialClientDetails"] == 0
    assert out["agInitialHasTechPills"] is False
    assert out["agExpandedClientDetails"] == 1
    assert out["vSubjLabels"] == ["本人", "公司 · acme", "合伙人 · alex"]
    assert out["vFormOpen"] is True
    assert out["vFieldLabelsCount"] >= 9
    assert out["vTextareaRows"] == ["2", "2", "2"]
    assert out["vFormClosedWhenAuditOpen"] is True
    assert out["vAuditClosedWhenFormOpen"] is True
    assert out["cleanDefault"] is True
    assert out["browserDomainChipCount"] == 6
    assert out["mv3StepCount"] == 3
    assert out["mv3HasInlineHandlers"] is False
    assert out["mv3HasRawLocalOnly"] is False
    assert out["aiCompactHead"] is True
    assert out["aiTitleClean"] is True
    assert out["cliUnknown"] is True
    assert out["plDescCleaned"] is True
    assert out["plCommunitySettingsBtn"] is True
    assert out["plHasManualSecs"] is True
    assert out["plHasRegRow"] is True
    assert out["ptrsCollapsed"] == 3 and out["notesCollapsed"] == 3 and out["ptrsExpanded"] == 5
    assert out["cmdkHumanized"] is True


def test_ui_audit_agents_vault_debug_fixes_jsdom(tmp_path: Path) -> None:
    """Regression suite for Track C & D audit fixes across agents_plugins.js, vault.js, and debug.js."""
    inline_re = re.compile(r"\bon(?:click|change|input|keydown|dblclick|submit)\s*=", re.IGNORECASE)
    for js_name in ("agents_plugins.js", "vault.js", "debug.js"):
        src = (_ASSETS_DIR / js_name).read_text(encoding="utf-8")
        assert not inline_re.search(src), f"{js_name} must have zero inline on* handlers"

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
    win.__toasts = [];
    win.__copied = [];
    win.__vaultPosts = [];
    win.__paused = false;
    win.__allConnected = true;
    win.__vaultUnlocked = false;
    win.__resolveSlowDecide = null;
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.navigator.clipboard = { writeText: async (v) => { win.__copied.push(String(v)); } };
    const now = Date.now();

    win.fetch = async (url, opts = {}) => {
      const u = String(url);
      const method = String((opts && opts.method) || 'GET').toUpperCase();
      const body = opts && opts.body ? JSON.parse(String(opts.body)) : null;
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj, text: async () => JSON.stringify(obj) });
      const fail = (status, obj) => ({ ok: false, status, json: async () => obj, text: async () => JSON.stringify(obj) });

      if (u === '/api/agents/uninstall' && method === 'POST') {
        if (body.client_id !== 'ag_1') return fail(400, { detail: 'Unknown client' });
        return ok({ ok: true, removed_layers: win.__paused ? ['paused_connection'] : ['skills'] });
      }
      if (u.startsWith('/api/agents/status')) {
        const clients = [
          {
            id: 'ag_1', name: 'Antigravity', vendor: 'Google',
            desc: 'Long client description that may truncate cleanly with tooltip',
            installed: true, detected: true,
            connected: !win.__paused, paused: win.__paused, up_to_date: true,
            token_bill: { startup_tokens: win.__paused ? 0 : 1200, is_legacy_4layer: false },
          },
          {
            id: 'ag_2', name: 'Claude Code', vendor: 'Anthropic',
            desc: 'CLI client',
            installed: true, detected: true,
            connected: win.__allConnected && !win.__paused, paused: win.__paused, up_to_date: true,
            token_bill: { startup_tokens: win.__paused ? 0 : 400, is_legacy_4layer: false },
          },
        ];
        return ok({
          paused: win.__paused,
          connected_count: clients.filter((c) => c.connected).length,
          installed_count: 2,
          total_startup_tokens: win.__paused ? 0 : 1600,
          visibility: { decisions_shareable: 2, memories_shareable: 4, raw_shareable: 10, raw_local_only: 2 },
          dream_status: { due: false, memory_index_lines: 20, memory_index_max_lines: 200, new_pending_episodes: 0 },
          clients,
          tools: [],
        });
      }
      if (u.startsWith('/api/agents/test')) {
        return ok({
          ok: true,
          handshake: { ok: true, server_name: 'Raw Memory', profile: 'lite', tool_count: 3, resource_count: 1, latency_ms: 12 },
          pack_preview: {
            pack: {
              active_decisions: [{ topic: 'storage_engine_policy', statement: '默认采用本地存储引擎，不依赖外部云端' }],
              memories: [{ kind: 'preference', title: 'reply_style_concise', body: '回复优先简洁直接' }],
              episodes: [],
            },
          },
        });
      }
      if (u.startsWith('/api/v1/connect/overview')) {
        return ok({
          ok: true,
          sources: { active_count: 2, total_events: 10, items: [] },
          local: { paused: win.__paused, connected_count: win.__paused ? 0 : 2, detected_count: 2, clients: [] },
          remote: {
            running: true, port: 8766, tunnel_mode: 'cloudflared',
            public_url: 'https://demo.trycloudflare.com', mcp_endpoint_url: 'https://demo.trycloudflare.com/mcp',
            active_grants_count: 0, grants: [],
            recent_audit: [
              { ts_ms: now - 5000, agent_label: 'Grok', tool: 'recall_memory', status: 'ok', latency_ms: 21 },
              { ts_ms: now - 2000, agent_label: 'Grok', tool: 'remember', status: 'scope_denied', latency_ms: 4 },
            ],
          },
          cloud_presets: [],
        });
      }
      if (u.startsWith('/api/plugins')) {
        return ok({
          plugins: [
            {
              id: 'cal.fail', name: '异常日历', version: '1.0.0', author: 'Community',
              source_namespace: 'calendar.caldav_demo',
              description: '同步日程并默认  local_only  保护隐私',
              enabled: true, default_privacy: 'local_only', counts: { total: 0 },
              last_run: { at_ms: now - 5000, ok: false, status: 'auth_required', notes: ['需要重新登录'] },
            },
          ],
          registries: [],
        });
      }
      if (u.startsWith('/api/vault/unlock')) {
        if (body && body.passphrase === 'wrong') {
          return fail(401, { detail: 'Invalid vault passphrase or tampered ciphertext' });
        }
        win.__vaultUnlocked = true;
        return ok({ ok: true, owner_token: 'tok_owner' });
      }
      if (u.startsWith('/api/vault/status')) {
        return ok({
          initialized: true,
          unlocked: win.__vaultUnlocked,
          owner_session_valid: win.__vaultUnlocked,
          blind_settings: { blind_approval_mode: 'natural_language' },
          extension_pairing: { paired: false, pending: [] },
          pending_requests: [
            { id: 'req_dns', mode: 'blind_http', agent_name: 'agent-x', purpose: 'Call internal API', http_method: 'GET', http_url: 'https://nonexistent.invalid/api' },
          ],
          pending_requests_count: 1,
          subjects: [{ subject_id: 'self' }],
          records: win.__vaultUnlocked ? [
            {
              id: 'rec_p1', kind: 'person_profile', subject_id: 'self', label: '本人档案',
              field_catalog: [{ field_key: 'birth_date', field_label: '出生日期', tier: 'approval_required' }],
              attachments: [{ id: 'att_p1', filename: 'scan.png', mime_type: 'image/png', byte_size: 2048 }],
            },
          ] : [],
        });
      }
      if (u === '/api/vault/record/rec_p1' && method === 'GET') {
        return ok({
          record: {
            id: 'rec_p1', kind: 'person_profile', subject_id: 'self', label: '本人档案',
            secret: { full_name: '张三', birth_date: '1992-05-18', extra_keep: 'preserved' },
          },
        });
      }
      if (u === '/api/vault/record' && method === 'POST') {
        win.__vaultPosts.push(body);
        return ok({ record: { id: body.record_id || 'rec_new' } });
      }
      if (u.startsWith('/api/vault/autofill/')) {
        return ok({
          basic_fields: { full_name: '张*三', birth_date: '1992-05-18', nickname: '小张同学' },
          tier_policy: { full_name: 'agent_readable', birth_date: 'approval_required' },
        });
      }
      if (u.startsWith('/api/vault/audit')) {
        return ok({
          audit: [
            { action: 'autofill_read', detail: 'Built autofill bundle for self (masked=True)', actor: 'workbench_owner', created_at: now - 3000 },
            { action: 'request_denied', detail: 'Denied blind_http request', actor: 'workbench_owner', created_at: now - 1000 },
          ],
        });
      }
      if (u.includes('/api/vault/requests/req_dns/decide')) {
        return new Promise((resolve) => {
          win.__resolveSlowDecide = () => resolve(fail(403, { detail: "DNS resolution failed for 'nonexistent.invalid' (fail-closed)" }));
        });
      }
      if (u.startsWith('/api/debug/overview')) {
        return ok({
          projects: [
            { project: 'proj-alpha', event_count: 10 },
            { project: 'proj-beta', event_count: 5 },
          ],
          fidelity: {
            avg_claim_support_rate: 1.0, total_claims_checked: 2, total_unsupported_claims: 0,
            durability_hygiene_rate: 1.0, total_noise_flags: 0, avg_episode_signal_coverage: 1.0,
            items: [{ item_kind: 'decision', item_id: 'd1', status: 'active', project: 'proj-alpha', topic_or_title: 'db_choice', statement: '使用 SQLite', claim_support_rate: 1.0, evidence_ids: ['e1'], evidence_quotes: [] }],
            episode_omissions: [],
          },
          adjudications: { total_adjudicated: 0, query_feedback_count: 0, latest_by_key: {} },
        });
      }
      if (u.startsWith('/api/debug/query')) {
        return ok({
          query: body.query, project: body.project, latency_ms: 15,
          pack: { approx_tokens: 120, max_tokens: 2500, cacheable_prefix_ratio: 0.7, project_profiles: [], rendered_markdown: '# ok' },
          raw_search_hits: [],
        });
      }
      if (u.startsWith('/api/debug/adjudicate')) return ok({ ok: true });
      if (u.startsWith('/api/debug/benchmarks/run-personal')) {
        return { ok: false, status: 500, text: async () => 'Internal Server Error', json: async () => { throw new SyntaxError('Unexpected token I'); } };
      }
      if (u.startsWith('/api/debug/benchmarks')) return ok({ frozen: null, personal: { configured: true, bench_path: 'personal_bench_v1.json' }, reports: [] });
      return ok({});
    };
  },
});

async function run() {
  const w = dom.window;
  const doc = w.document;
  await new Promise((r) => setTimeout(r, 240));
  const origToast = w.showToast;
  w.showToast = (m) => { w.__toasts.push(String(m || '')); if (typeof origToast === 'function') origToast(m); };

  // 1. Agents Local (REC-258): deduplicated actions, zero amber/legacy noise when no legacy clients, bulk CTA '全部已接入 ✓', handshake humanization
  const agTab = doc.getElementById('tab-agents');
  const agLocalActsText = agTab.querySelector('.chub-local-acts')?.textContent || '';
  const bulkBtn = agTab.querySelector('[data-chub-action="install-all-local"]');
  const bulkAllDone = Boolean(bulkBtn?.disabled && bulkBtn.textContent.includes('全部已接入 ✓'));
  const noHygieneClutter = !agTab.querySelector('.chub-hygiene-bar') && !agTab.querySelector('.chub-slim-tip');
  const cardHasNoVerboseDesc = !agTab.querySelector('.ag-client-desc');
  await w.runAgentHandshakeTest(false);
  const hsText = agTab.textContent || '';

  await w.uninstallAgentClient('ag_1', 'Demo');
  const disconnected = w.__toasts.at(-1);

  // Paused bindings may still be revoked so resume cannot silently restore them.
  w.__paused = true;
  await w.loadAgents(true);
  const pausedActions = Array.from(agTab.querySelectorAll('.agent-card .ag-client-foot button:not(.ag-detail-toggle)'));
  const pausedCardBtnTexts = pausedActions.map((b) => b.textContent.trim());
  const canRevokePaused = pausedActions.every((b) => !b.disabled
    && b.dataset.agAction === 'uninstall-client'
    && b.getAttribute('aria-label')?.includes(b.dataset.clientName)
    && b.getAttribute('aria-label')?.includes('保持断开'));

  await w.uninstallAgentClient('ag_1', 'Demo');
  const revoked = w.__toasts.at(-1);
  await w.uninstallAgentClient('unknown', 'Demo');
  const disconnectError = w.__toasts.at(-1);

  // Remote tab localized audit
  agTab.querySelector('[data-chub-action="set-tab"][data-chub-tab="remote"]')?.click();
  await new Promise((r) => setTimeout(r, 40));
  const remoteAuditText = agTab.querySelector('.chub-audit-list')?.textContent || '';

  // 2. Plugins: .is-warn border on failing plugin, double space cleanup, hidden raw namespace, detail .md-switch
  w.switchTab('plugins');
  await new Promise((r) => setTimeout(r, 120));
  const plTab = doc.getElementById('tab-plugins');
  const failCard = plTab.querySelector('.market-card');
  const failCardWarn = Boolean(failCard?.classList.contains('is-warn') && !failCard.classList.contains('connected'));
  const failCardDesc = failCard?.querySelector('.pl-card-desc')?.textContent || '';
  const failCardSubtitleHasRawNs = (failCard?.textContent || '').includes('calendar.caldav_demo');
  plTab.querySelector('[data-pl-action="select-detail"][data-plugin-id="cal.fail"]')?.click();
  const detailHasSwitch = Boolean(plTab.querySelector('.md-switch[data-pl-action="toggle-enabled"]'));

  // 3. CmdK: Enter jumps, duplicate body hidden
  w.eval("STATE.cmdkOpen = true; STATE.cmdkItems = [{ title: 'local_first_rule', body: '所有数据留在本机。', kind: '决策', group: '记忆', subtitle: 'alpha', privacy_tier: 'shareable', nav: 'memory', t_ms: Date.now() }]; STATE.cmdkSelectedIdx = 0; renderCmdK();");
  const cmdkPreviewText = doc.querySelector('.cmdk-preview')?.textContent || '';
  const cmdkBodyOccurrences = (cmdkPreviewText.match(/所有数据留在本机/g) || []).length;
  doc.dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
  const tabAfterCmdkEnter = w.eval('STATE.tab');

  // 4. Vault: unlock card ABOVE pending requests, localized wrong-pw error, birth_date masking, T3 legend, Edit flow, busy decideVaultRequest, localized audit + preview toggle, preview link split
  w.switchTab('vault');
  await new Promise((r) => setTimeout(r, 140));
  const vTab = doc.getElementById('tab-vault');
  const authCard = vTab.querySelector('.vault-auth-card');
  const warnCard = vTab.querySelector('.vault-card--warn');
  const unlockBeforePending = Boolean(authCard && warnCard && (authCard.compareDocumentPosition(warnCard) & w.Node.DOCUMENT_POSITION_FOLLOWING));
  doc.getElementById('vaultPw').value = 'wrong';
  await w.vaultAuth('unlock');
  const wrongPwErr = doc.getElementById('vaultAuthErr')?.textContent?.trim() || '';

  doc.getElementById('vaultPw').value = 'correct';
  await w.vaultAuth('unlock');
  await new Promise((r) => setTimeout(r, 100));
  const unlockedSub = vTab.querySelector('.tl-head .tl-sub')?.textContent?.trim() || '';
  const autofillText = doc.getElementById('autofillView')?.textContent || '';
  const hasT3Legend = (vTab.textContent || '').includes('隐私加密');

  // Edit record flow
  vTab.querySelector('[data-v-action="edit-rec"][data-record-id="rec_p1"]')?.click();
  await new Promise((r) => setTimeout(r, 80));
  const editFormSubjVal = doc.getElementById('vSubj')?.value || '';
  const editFormNameVal = doc.getElementById('vf_full_name')?.value || '';
  const formBeforePending = Boolean(
    doc.getElementById('vaultFormCard') && vTab.querySelector('.vault-card--warn')
    && (doc.getElementById('vaultFormCard').compareDocumentPosition(vTab.querySelector('.vault-card--warn')) & w.Node.DOCUMENT_POSITION_FOLLOWING)
  );
  doc.getElementById('vf_full_name').value = '张三更新';
  await w.saveVaultForm();
  await new Promise((r) => setTimeout(r, 80));
  const savedEditPost = w.__vaultPosts[0] || null;

  // Busy loading state + localized DNS error on decideVaultRequest
  w.__toasts = [];
  const decidePromise = w.decideVaultRequest('req_dns', true);
  await new Promise((r) => setTimeout(r, 20));
  const busyApproveBtn = vTab.querySelector('[data-v-action="decide-request"][data-req-id="req_dns"][data-approve="1"]');
  const busyStateShown = Boolean(busyApproveBtn?.disabled && busyApproveBtn.textContent.trim() === '处理中…');
  if (typeof w.__resolveSlowDecide === 'function') w.__resolveSlowDecide();
  await decidePromise;
  const dnsErrorToast = w.__toasts.find((t) => t.includes('连接目标接口失败')) || '';

  // Audit localization + preview filter toggle
  await w.loadVaultAudit();
  const auditDefaultText = vTab.textContent || '';
  const auditHidesNoisyByDefault = auditDefaultText.includes('已拒绝授权请求') && !auditDefaultText.includes('自动填表读取') && auditDefaultText.includes('含界面预览记录 (+1)');
  vTab.querySelector('[data-v-action="toggle-audit-preview"]')?.click();
  const auditShowsNoisyAfterToggle = (vTab.textContent || '').includes('自动填表读取');

  // Attachment preview link split
  vTab.querySelector('[data-v-action="preview-att"]')?.click();
  const openLink = doc.getElementById('previewOpenLink');
  const dlLink = doc.getElementById('previewDownloadLink');
  const previewLinksSplitOk = Boolean(
    openLink && !openLink.hasAttribute('download') && openLink.getAttribute('href')?.includes('?preview=1')
    && dlLink && dlLink.hasAttribute('download') && dlLink.textContent.trim() === '下载原件'
  );
  w.closePreviewModal();

  // 5. Debug: #qProject persists, safe non-JSON error handling, localized Fidelity/Benchmarks, zero legacy .pill/.sub-seg
  w.switchTab('debug');
  await new Promise((r) => setTimeout(r, 120));
  const dbgTab = doc.getElementById('tab-debug');
  const qProj = doc.getElementById('qProject');
  qProj.value = 'proj-beta';
  qProj.dispatchEvent(new w.Event('change', { bubbles: true }));
  doc.getElementById('qInput').value = '测试项目筛选持久化';
  await w.runDebugQuery();
  const persistedProj = doc.getElementById('qProject')?.value || '';

  w.setDebugSub('memory');
  await new Promise((r) => setTimeout(r, 60));
  const fidelityText = doc.getElementById('tab-debug-fidelity')?.textContent || '';
  w.__toasts = [];
  await w.submitVerdict('decision', 'd1', 'accurate', 'note_d1', 'proj-alpha', 'db_choice');
  const localizedVerdictToast = w.__toasts.find((t) => t.includes('已保存人工裁决：准确')) || '';

  w.setDebugSub('benchmarks');
  await new Promise((r) => setTimeout(r, 60));
  w.__toasts = [];
  await w.runPersonalRegression(null);
  const nonJsonBenchToast = w.__toasts[0] || '';

  const dbgLegacyControls = dbgTab.querySelectorAll('#tab-query .pill, #tab-benchmarks .pill, #tab-debug-fidelity .pill, #tab-debug-fidelity .sub-seg').length;

  console.log(JSON.stringify({
    errs: w.__errs,
    agLocalActsNoDup: !agLocalActsText.includes('测试 MCP 握手') && !agLocalActsText.includes('重建目录'),
    bulkAllDone,
    noHygieneClutter,
    cardHasNoVerboseDesc,
    hsHumanized: hsText.includes('默认采用本地存储引擎') && !hsText.includes('storage_engine_policy') && hsText.includes('偏好'),
    pausedCardBtnTexts,
    canRevokePaused, disconnected, revoked, disconnectError,
    remoteAuditLocalized: remoteAuditText.includes('召回记忆') && remoteAuditText.includes('成功') && remoteAuditText.includes('权限不足'),
    failCardWarn,
    failCardDescClean: failCardDesc.includes('同步日程') && !/仅本机|local_only|旧版受限记录|  /.test(failCardDesc),
    failCardSubtitleHasRawNs,
    detailHasSwitch,
    cmdkBodyOccurrences,
    tabAfterCmdkEnter,
    unlockBeforePending,
    wrongPwErr,
    unlockedSub,
    birthDateMasked: autofillText.includes('1992-**-**') && !autofillText.includes('1992-05-18'),
    hasT3Legend,
    editFormSubjVal,
    editFormNameVal,
    formBeforePending,
    savedEditPost,
    busyStateShown,
    dnsErrorToast,
    auditHidesNoisyByDefault,
    auditShowsNoisyAfterToggle,
    previewLinksSplitOk,
    persistedProj,
    fidelityLocalized: fidelityText.includes('证据支撑度') && fidelityText.includes('无异常') && !fidelityText.includes('Claim Support'),
    localizedVerdictToast,
    nonJsonBenchToast,
    dbgLegacyControls,
  }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom_script(tmp_path, "ui_audit_c_d_fixes", script)
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"
    assert out["agLocalActsNoDup"] is True
    assert out["bulkAllDone"] is True
    assert out["noHygieneClutter"] is True
    assert out["cardHasNoVerboseDesc"] is True
    assert out["hsHumanized"] is True
    assert out["pausedCardBtnTexts"] == ["断开", "断开"]
    assert out["canRevokePaused"] is True
    assert out["disconnected"].startswith("已断开 Demo") and "原对话" in out["disconnected"]
    assert out["revoked"].startswith("已断开 Demo") and "不会重新连接" in out["revoked"]
    assert out["disconnectError"] == "断开失败：Unknown client"
    assert out["remoteAuditLocalized"] is True
    assert out["failCardWarn"] is True
    assert out["failCardDescClean"] is True
    assert out["failCardSubtitleHasRawNs"] is False
    assert out["detailHasSwitch"] is True
    assert out["cmdkBodyOccurrences"] == 1
    assert out["tabAfterCmdkEnter"] == "memory"
    assert out["unlockBeforePending"] is True
    assert out["wrongPwErr"] == "主口令不正确，请重试"
    assert "本地加密存储" in out["unlockedSub"]
    assert out["birthDateMasked"] is True
    assert out["hasT3Legend"] is True
    assert out["editFormSubjVal"] == "本人"
    assert out["editFormNameVal"] == "张三"
    assert out["formBeforePending"] is True
    assert out["savedEditPost"]["record_id"] == "rec_p1"
    assert out["savedEditPost"]["subject_id"] == "self"
    assert out["savedEditPost"]["payload"]["full_name"] == "张三更新"
    assert out["savedEditPost"]["payload"]["extra_keep"] == "preserved"
    assert out["busyStateShown"] is True
    assert "连接目标接口失败，已按安全策略拦截" in out["dnsErrorToast"]
    assert out["auditHidesNoisyByDefault"] is True
    assert out["auditShowsNoisyAfterToggle"] is True
    assert out["previewLinksSplitOk"] is True
    assert out["persistedProj"] == "proj-beta"
    assert out["fidelityLocalized"] is True
    assert "已保存人工裁决：准确" in out["localizedVerdictToast"]
    assert "SyntaxError" not in out["nonJsonBenchToast"] and "Internal Server Error" in out["nonJsonBenchToast"]
    assert out["dbgLegacyControls"] == 0


