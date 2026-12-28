"""Wave 3G-3 Workbench mobile & terminology polish regression tests.

Covers the 3 real-data Desktop/Mobile UX issues reported by @ui-inspector (#183, #205):
1. Retired terminology cleanup in AI-Chat `历史导入` header (`本机解析`, not `仅本机`).
2. Narrow-viewport (`<= 760px`) auto-scroll into view when opening AI-Chat `历史导入`
   (smooth scroll guarded for JSDOM where `scrollIntoView` may be undefined).
3. Mobile `390px` L0 Debug 4-tab bar (`#debugSubNav`) responsive CSS + mobile Settings
   modal `text-wrap: pretty` and balanced gutters to prevent orphan single-char wraps.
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
_CHANNELS_JS = _ASSETS_DIR / "channels.js"
_CSS_PATH = _ASSETS_DIR / "workbench.css"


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


def _run_node(tmp_path: Path, script: str, *args: str) -> dict:
    node_bin = shutil.which("node")
    jsdom_dir = _find_jsdom_node_modules()
    assert node_bin, "node binary required for JSDOM UI test"
    assert jsdom_dir is not None, "jsdom package required under extensions/browser/node_modules"

    env = dict(os.environ)
    env["NODE_PATH"] = str(jsdom_dir)
    proc = subprocess.run(
        [node_bin, "-e", script, *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
        timeout=30.0,
    )
    assert proc.returncode == 0, f"Node JSDOM check failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()]
    assert lines, "Expected JSON output from Node JSDOM script"
    return json.loads(lines[-1])


def test_wave3g_channels_js_syntax_and_zero_inline_handlers() -> None:
    node_bin = shutil.which("node")
    assert node_bin, "node binary required"
    chk = subprocess.run([node_bin, "--check", str(_CHANNELS_JS)], capture_output=True, text=True, timeout=10.0)
    assert chk.returncode == 0, f"Syntax error in channels.js: {chk.stderr}"
    src = _CHANNELS_JS.read_text(encoding="utf-8")
    inline_re = re.compile(r"\bon(?:click|change|input|keydown|dblclick)\s*=", re.IGNORECASE)
    assert not inline_re.search(src), "Unexpected inline event handler in channels.js"


def test_wave3g_css_debug_subnav_and_settings_mobile_polish() -> None:
    css = _CSS_PATH.read_text(encoding="utf-8")

    # 1. Settings modal description uses text-wrap: pretty globally and inside mobile breakpoint
    row_s_m = re.search(r"\.settings-row-s\s*\{([^}]*)\}", css)
    assert row_s_m and "text-wrap: pretty" in row_s_m.group(1)

    dhead_sub_m = re.search(r"\.ch-dhead-sub\s*\{([^}]*)\}", css)
    assert dhead_sub_m and "text-wrap: pretty" in dhead_sub_m.group(1)

    # 2. @media (max-width: 720px) block covers #debugSubNav, .dbg-raw-stage, and mobile Settings modal
    m720 = re.search(r"@media\s*\(max-width:\s*720px\)\s*\{([\s\S]*?)\n\s*\}\n\s*@media\s*\(max-width:\s*520px\)", css)
    assert m720, "Expected @media (max-width: 720px) followed by @media (max-width: 520px) responsive rules"
    block720 = m720.group(1)
    assert "#debugSubNav" in block720
    assert "max-width: 100%" in block720
    assert "#debugSubNav .md-seg-btn" in block720
    assert "font-size: 12px" in block720
    assert "min-width: 0" in block720
    assert ".dbg-raw-stage" in block720 and "height: auto" in block720
    assert "#settingsModal.modal-bg" in block720
    assert ".settings-row-s" in block720 and "text-wrap: pretty" in block720

    # 3. @media (max-width: 520px) switches #debugSubNav to a balanced 2x2 grid so 390px never clips tab 4
    m520 = re.search(r"@media\s*\(max-width:\s*520px\)\s*\{([\s\S]*?)\n\s*\}\n\s*\.mdm-rail-empty", css)
    assert m520, "Expected @media (max-width: 520px) #debugSubNav 2x2 grid rule"
    block520 = m520.group(1)
    assert "#debugSubNav" in block520
    assert "display: grid" in block520
    assert "grid-template-columns: repeat(2, minmax(0, 1fr))" in block520

    # 4. Rendered workbench HTML retains all 4 debug tab labels inside #debugSubNav
    html = _render_workbench_html()
    assert 'id="debugSubNav"' in html
    for label in ("检索与上下文预览", "L0 原始采集记录", "基准评测", "忠实度裁决"):
        assert label in html


def _extract_css_block(css: str, start_brace: int) -> str:
    depth = 0
    for i in range(start_brace, len(css)):
        ch = css[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return css[start_brace + 1 : i]
    raise AssertionError("Unclosed CSS block")


def test_wave3h_mobile_split_pane_grid_clamp_and_anti_pan_css() -> None:
    """Wave 3H-3: Prevent long unbreakable .mid-col rows from bloating mobile .split-pane past 100%."""
    css = _CSS_PATH.read_text(encoding="utf-8")

    # Mobile @media (max-width: 860px) shell block must clamp .split-pane with minmax(0, 1fr), never bare 1fr
    m860 = re.search(r"@media\s*\(max-width:\s*860px\)\s*\{(?=\s*body\s*\{)", css)
    assert m860, "Expected mobile @media (max-width: 860px) layout block"
    block860 = _extract_css_block(css, m860.end() - 1)

    split_m = re.search(r"\.split-pane\s*\{([^}]*)\}", block860)
    assert split_m, "Expected .split-pane rule inside @media (max-width: 860px)"
    split_body = split_m.group(1)
    assert "grid-template-columns: minmax(0, 1fr)" in split_body
    assert not re.search(r"grid-template-columns:\s*1fr\b", split_body)
    assert "min-width: 0" in split_body
    assert "max-width: 100%" in split_body

    # Mobile .mid-col and .detail-col must clamp width to 100% so grid items cannot overflow
    cols_m = re.search(r"\.mid-col\s*,\s*\.detail-col\s*\{([^}]*)\}", block860)
    assert cols_m, "Expected .mid-col, .detail-col clamp rule inside @media (max-width: 860px)"
    assert "min-width: 0" in cols_m.group(1)
    assert "max-width: 100%" in cols_m.group(1)

    # Mobile .mid-item and shared .ch-import-form must wrap unbreakable text cleanly
    mid_item_mobile_m = re.search(r"\.mid-item\s*\{([^}]*)\}", block860)
    assert mid_item_mobile_m, "Expected .mid-item anti-overflow rule inside @media (max-width: 860px)"
    assert "min-width: 0" in mid_item_mobile_m.group(1)
    assert "overflow-wrap: anywhere" in mid_item_mobile_m.group(1)

    base_mid_item_m = re.search(r"\n\s*\.mid-item\s*\{([^}]*)\}", css)
    assert base_mid_item_m
    assert "min-width: 0" in base_mid_item_m.group(1)
    assert "overflow-wrap: anywhere" in base_mid_item_m.group(1)

    import_form_m = re.search(r"\.ch-import-form\s*\{([^}]*)\}", css)
    assert import_form_m
    assert "min-width: 0" in import_form_m.group(1)
    assert "overflow-wrap: anywhere" in import_form_m.group(1)


def test_wave3g_ai_import_copy_and_narrow_autoscroll_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('node:fs');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');

function makeScenario({ width, wrapDetailCol, defineScrollIntoView }) {
  const dom = new JSDOM('<main></main>', { runScripts: 'outside-only' });
  const win = dom.window;
  Object.defineProperty(win, 'innerWidth', { value: width, configurable: true });

  const scrollCalls = [];
  if (defineScrollIntoView) {
    win.Element.prototype.scrollIntoView = function (opts) {
      scrollCalls.push({
        tag: this.tagName,
        className: this.className,
        hasExtInput: Boolean(this.querySelector('#aiExtensionId')),
        opts,
      });
    };
  } else {
    delete win.Element.prototype.scrollIntoView;
  }

  const host = win.document.querySelector('main');
  win.STATE = { aiShowSources: false };
  win.esc = (s) => String(s).replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;');
  win.showToast = () => {};
  win.eval(
    fs.readFileSync(process.argv[1], 'utf8') +
      '\nwindow.bind=_bindChannelsEvents;window.panel=_aiWebPanel;window.act=_aiSourceAction;'
  );
  win.renderChannels = () => {
    if (!win.STATE.aiShowSources) {
      host.innerHTML = '<button data-ch-action="ai-sources">历史导入</button>';
      return;
    }
    host.innerHTML = wrapDetailCol
      ? `<div class="split-pane"><div class="mid-col"></div><div class="detail-col">${win.panel()}</div></div>`
      : win.panel();
  };
  win.loadAIChatSessions = async () => {};
  win.fetch = async (url, opts) => {
    if (url === '/api/channels/ai_chat/extension') {
      const id = opts?.method === 'POST' ? JSON.parse(opts.body).extension_id : '';
      return { ok: true, status: 200, json: async () => ({ extension_id: id }) };
    }
    return { ok: false, status: 404, json: async () => ({}) };
  };
  win.bind(host);
  win.renderChannels();
  return { win, host, scrollCalls };
}

async function clickAction(host, action) {
  const btn = host.querySelector(`[data-ch-action="${action}"]`);
  assert(btn, `missing action button ${action}`);
  btn.click();
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
}

(async () => {
  // 1. Mobile 390px inside .detail-col -> scrolls .detail-col into view + header uses 本机解析 (never 仅本机)
  const mobileSplit = makeScenario({ width: 390, wrapDetailCol: true, defineScrollIntoView: true });
  await clickAction(mobileSplit.host, 'ai-sources');
  const headerText = mobileSplit.host.querySelector('.ch-dhead')?.textContent || '';
  const chipText = mobileSplit.host.querySelector('.ch-dhead .chip')?.textContent?.trim() || '';
  const callsAfterOpenSplit = mobileSplit.scrollCalls.slice();

  // Approving an extension inside the already-open panel must NOT re-trigger scrollIntoView
  mobileSplit.host.querySelector('#aiExtensionId').value = 'a'.repeat(32);
  await clickAction(mobileSplit.host, 'ai-approve');
  const callsAfterApprove = mobileSplit.scrollCalls.slice();

  // Closing via 返回会话 must NOT trigger scrollIntoView
  await clickAction(mobileSplit.host, 'ai-sources');
  const callsAfterClose = mobileSplit.scrollCalls.slice();
  mobileSplit.win.close();

  // 2. Mobile 390px standalone panel (no .detail-col) -> falls back to #aiExtensionId parent card (.ch-import-form)
  const mobileCard = makeScenario({ width: 390, wrapDetailCol: false, defineScrollIntoView: true });
  await clickAction(mobileCard.host, 'ai-sources');
  const callsStandalone = mobileCard.scrollCalls.slice();
  mobileCard.win.close();

  // 3. Mobile 390px without Element.prototype.scrollIntoView -> guarded cleanly without throwing
  const mobileNoScrollFn = makeScenario({ width: 390, wrapDetailCol: true, defineScrollIntoView: false });
  await clickAction(mobileNoScrollFn.host, 'ai-sources');
  const noThrowExtInputPresent = Boolean(mobileNoScrollFn.host.querySelector('#aiExtensionId'));
  mobileNoScrollFn.win.close();

  // 4. Desktop 1440px -> must NOT auto-scroll when opening 历史导入
  const desktop = makeScenario({ width: 1440, wrapDetailCol: true, defineScrollIntoView: true });
  await clickAction(desktop.host, 'ai-sources');
  const desktopCalls = desktop.scrollCalls.slice();
  desktop.win.close();

  console.log(JSON.stringify({
    headerText,
    chipText,
    callsAfterOpenSplit,
    callsAfterApproveCount: callsAfterApprove.length,
    callsAfterCloseCount: callsAfterClose.length,
    callsStandalone,
    noThrowExtInputPresent,
    desktopCalls,
  }));
})().catch((err) => { console.error(err); process.exit(1); });
"""
    out = _run_node(tmp_path, script, str(_CHANNELS_JS))

    # Retired terminology check
    assert out["chipText"] == "本机解析"
    assert "本机解析" in out["headerText"]
    assert "仅本机" not in out["headerText"]

    # Mobile split-pane scroll check
    assert len(out["callsAfterOpenSplit"]) == 1
    first = out["callsAfterOpenSplit"][0]
    assert "detail-col" in first["className"]
    assert first["hasExtInput"] is True
    assert first["opts"] == {"behavior": "smooth", "block": "start", "inline": "nearest"}
    assert out["callsAfterApproveCount"] == 1
    assert out["callsAfterCloseCount"] == 1

    # Mobile standalone fallback to pairing card (#aiExtensionId parent card)
    assert len(out["callsStandalone"]) == 1
    standalone = out["callsStandalone"][0]
    assert "ch-import-form" in standalone["className"]
    assert standalone["hasExtInput"] is True
    assert standalone["opts"] == {"behavior": "smooth", "block": "start", "inline": "nearest"}

    # Missing scrollIntoView guard & desktop non-interference
    assert out["noThrowExtInputPresent"] is True
    assert out["desktopCalls"] == []


def test_wave3g_full_workbench_debug_and_settings_jsdom(tmp_path: Path) -> None:
    wb_html = _render_workbench_html()
    payload_path = tmp_path / "wave3g_wb_payload.json"
    payload_path.write_text(json.dumps({"html": wb_html}), encoding="utf-8")

    script = r"""
const fs = require('node:fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#debug',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(w) {
    w.__errs = [];
    w.__scrolls = [];
    Object.defineProperty(w, 'innerWidth', { value: 390, configurable: true });
    w.Element.prototype.scrollIntoView = function (opts) {
      w.__scrolls.push({ cls: this.className || '', hasExt: Boolean(this.querySelector('#aiExtensionId')), opts });
    };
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
        return ok({
          channels: [
            { source: 'ai_chat', product_name: 'AI 对话', enabled: true, counts: { total: 42 } },
          ],
          im_sessions: [],
        });
      }
      if (u.startsWith('/api/channels/ai_chat/sessions')) {
        return ok({
          total_sessions: 1,
          matched_sessions: 1,
          total_turns: 2,
          offset: 0,
          by_provider: { chatgpt: 1 },
          sessions: [
            {
              session_id: 'sess-long-preview',
              provider: 'chatgpt',
              title: 'Daily check for FateSense (@fatesenseapp) ' + 'x'.repeat(80),
              preview: 'https://x.com/fatesenseapp/notifications/' + 'unbreakable_token_'.repeat(12),
              turn_count: 2,
              last_t_start: 1700000000,
            },
          ],
        });
      }
      if (u.startsWith('/api/channels/ai_chat/extension')) {
        return ok({ extension_id: '' });
      }
      if (u.startsWith('/api/debug/overview')) return ok({ projects: [] });
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: {} });
      if (u.startsWith('/api/agents/status')) return ok({ clients: [], connected_count: 0 });
      if (u.startsWith('/api/plugins')) return ok({ plugins: [], registries: [] });
      if (u.startsWith('/api/v2/md-memory/index')) return ok({ enabled: false });
      if (u.startsWith('/api/vault/status')) return ok({ initialized: false, unlocked: false });
      return ok({});
    };
  },
});

(async () => {
  const w = dom.window;
  const doc = w.document;
  await new Promise((r) => setTimeout(r, 200));

  // Verify L0 Debug 4-tab bar markup
  const debugTabs = Array.from(doc.querySelectorAll('#debugSubNav .md-seg-btn')).map((b) => b.textContent.trim());

  // Open L0 raw inspector -> click AI chat chip -> click 历史导入 on 390px viewport
  w.setDebugSub('raw');
  await new Promise((r) => setTimeout(r, 120));
  doc.querySelector('[data-dbg-raw-src="ai_chat"]')?.click();
  await new Promise((r) => setTimeout(r, 80));
  const importBtn = doc.querySelector('#tab-debug-raw-stage [data-ch-action="ai-sources"]');
  importBtn?.click();
  await new Promise((r) => setTimeout(r, 80));

  const aiHeadText = doc.querySelector('#tab-debug-raw-stage .ch-dhead')?.textContent || '';
  const aiChipText = doc.querySelector('#tab-debug-raw-stage .ch-dhead .chip')?.textContent?.trim() || '';

  // Open Settings modal -> verify settings-row-s elements render cleanly
  w.openSettingsModal();
  const settingsDescCount = doc.querySelectorAll('#settingsModalBody .settings-row-s').length;
  const onboardingDesc = doc.querySelector('#settingsModalBody [data-settings-action="open-onboarding"]')
    ?.closest('.settings-row')?.querySelector('.settings-row-s')?.textContent.trim() || '';

  console.log(JSON.stringify({
    errs: w.__errs,
    debugTabs,
    aiHeadText,
    aiChipText,
    scrolls: w.__scrolls,
    settingsDescCount,
    onboardingDesc,
  }));
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_node(tmp_path, script, str(payload_path))
    assert out["errs"] == []
    assert out["debugTabs"] == ["检索与上下文预览", "L0 原始采集记录", "基准评测", "忠实度裁决"]
    assert out["aiChipText"] == "本机解析"
    assert "仅本机" not in out["aiHeadText"]
    assert any(
        s["hasExt"] and s["opts"] == {"behavior": "smooth", "block": "start", "inline": "nearest"}
        for s in out["scrolls"]
    )
    assert out["settingsDescCount"] >= 5
    assert "采集权限" in out["onboardingDesc"] and "助手连接" in out["onboardingDesc"]
