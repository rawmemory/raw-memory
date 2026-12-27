"""Wave 3W-5 Workbench Knowledge, Diagram, Graph, Onboarding, Skills & Vault Frontend Fixes.

Covers all 10 P0/P1/P2 root causes from #655:
1. [P0-1] `knowledge_diagram.js`: XML-escape `safeFont` & validated `bgVal`, plus `img.onerror`
          always revoking `svgUrl` Blob URL with non-fatal user feedback.
2. [P0-2] `knowledge.js`: route `loadVaultPageFull` and remaining raw `fetch()` sites through
          `_knFetchJson`/`fetchJsonChecked`, add `reqSeq` + `AbortController`, cap `vaultPageCache`
          to 60 entries (LRU).
3. [P0-3] `knowledge.js`: cap ForceAtlas2 rendered atlas nodes to <= 160 hubs (preserving focus)
          with HUD overflow badge and time-sliced pre-paint settling (`<= 24ms` sync budget).
4. [P1-4] `workbench.css`: mobile `<= 860px` `.kn-atlas-stage` concrete usable height
          `min-height: max(460px, calc(100dvh - 150px))` fixing 178px collapse.
5. [P1-5] `onboarding.js`: `onboardingSessionSeq` post-await guard stopping closed-overlay poll
          leaks, `document.hidden` pause, in-flight overlap guard, and full `fetchJsonChecked`
          migration with `typeof fetch !== "function"` JSDOM safety.
6. [P1-6] `skills_center.js`: `reqSeq` + `AbortController` on `loadSkillsLibrary(true)` preventing
          stale clobber/premature `loading=false`, and full `fetchJsonChecked` migration.
7. [P1-7] `knowledge.js`: `_knOrgTickTimer` / `_knOrgPollTimer` `document.hidden` pause, overlap
          guard, and bounded 10-minute stall cutoff surfacing stalled state.
8. [P1-8] `vault.js`: `_hydrateVaultThumbnails` concurrency queue (max 4), `_vaultThumbCache`
          LRU cap (max 80 revoking evicted `blob:` URLs), and JSON `fetch()` migration to
          `_vaultFetchJson` while preserving binary/blob/multipart upload paths.
9. [P2-9] `memory_graph.js`: deterministic client-side cap (`<= 180` nodes / `<= 450` edges) in
          `_normalizeGraph` prioritizing focus and highest-weight edges.
10. [P2-10] Keyboard & dialog a11y: `Escape` dismissal + focus restoration for all 3 `role="dialog"`
            popovers in `knowledge.js`, `Enter`/`Space` on `.vault-dropzone` in `vault.js`, and
            `Tab`/`Shift+Tab` focus trap cycling in `#onboardingOverlay` (`onboarding.js`).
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
_TARGET_JS_FILES = (
    "knowledge.js",
    "knowledge_diagram.js",
    "memory_graph.js",
    "onboarding.js",
    "skills_center.js",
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
        timeout=45.0,
    )
    assert proc.returncode == 0, f"JSDOM {name} failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()]
    assert lines, f"Expected JSON summary line from JSDOM {name}"
    return json.loads(lines[-1])


def test_wave3w_static_syntax_raw_fetch_audit_and_mobile_css() -> None:
    node_bin = shutil.which("node")
    assert node_bin, "node binary required"

    inline_re = re.compile(r"\bon(?:click|change|input|keydown|dblclick)\s*=", re.IGNORECASE)
    raw_fetch_re = re.compile(r"\bfetch\s*\(")

    expected_raw_fetch_lines = {
        "knowledge.js": 1,         # fallback inside _knFetchJson only
        "knowledge_diagram.js": 0,
        "memory_graph.js": 0,
        "onboarding.js": 1,        # fallback inside _obFetchJson only
        "skills_center.js": 1,     # fallback inside _skcFetchJson only
        "vault.js": 6,             # _vaultFetchJson fallback + 5 binary/blob/FormData paths
    }

    for fn in _TARGET_JS_FILES:
        path = _ASSETS_DIR / fn
        chk = subprocess.run([node_bin, "--check", str(path)], capture_output=True, text=True, timeout=10.0)
        assert chk.returncode == 0, f"Syntax error in {fn}: {chk.stderr}"
        src = path.read_text(encoding="utf-8")
        assert not inline_re.search(src), f"Unexpected inline event handler in {fn}"
        fetch_lines = [ln for ln in src.splitlines() if raw_fetch_re.search(ln)]
        assert len(fetch_lines) == expected_raw_fetch_lines[fn], (
            f"{fn}: expected {expected_raw_fetch_lines[fn]} raw fetch() lines, got {len(fetch_lines)}: {fetch_lines}"
        )

    # Verify P1-4 mobile CSS rule exists AFTER base `.kn-atlas-stage` declaration
    css_src = (_ASSETS_DIR / "workbench.css").read_text(encoding="utf-8")
    base_stage_idx = css_src.find(".kn-atlas-stage {")
    assert base_stage_idx > 0
    mobile_rule_re = re.compile(
        r"@media\s*\(max-width:\s*860px\)\s*\{[\s\S]*?\.kn-atlas-stage\s*\{[\s\S]*?min-height:\s*460px;[\s\S]*?height:\s*max\(460px,\s*calc\(100dvh\s*-\s*184px\)\)",
    )
    m = mobile_rule_re.search(css_src, pos=base_stage_idx)
    assert m is not None, "Missing @media (max-width: 860px) .kn-atlas-stage min-height rule after base rule"


def test_wave3w_jsdom_boot_safe_without_fetch(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#today',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(w) {
    w.__errs = [];
    w.addEventListener('error', (e) => w.__errs.push(String(e.message || e.error || 'err')));
    w.addEventListener('unhandledrejection', (e) => w.__errs.push(String(e.reason || 'rej')));
    w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    delete w.fetch;
  },
});

(async () => {
  const w = dom.window;
  await new Promise((r) => setTimeout(r, 120));
  await w.loadOnboardingState(true);
  await w.openOnboardingOverlay(4);
  const state=w.eval('ONBOARDING_STATE');
  state.summary={total_events:1};
  await w._obRunFirstExtraction();
  const unavailable=state.extractStatusText;
  const noPending=!state.extractRunning && state.extractPollTimer === null;
  w.closeOnboardingOverlay(false);
  await w.loadSkillsLibrary(true);
  await w.loadKnowledgeStatusBadge();
  await w.loadVaultPageFull('wiki/a.md');
  await new Promise((r) => setTimeout(r, 40));
  console.log(JSON.stringify({ errs: w.__errs, unavailable, noPending }));
  dom.window.close();
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
    res = _run_jsdom(tmp_path, "boot_no_fetch", script)
    assert res["errs"] == []
    assert "未开始提取" in res["unavailable"]
    assert res["noPending"] is True


def test_wave3w_p0_1_svg_escaping_and_png_onerror_blob_revoke_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#knowledge',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(w) {
    w.__errs = [];
    w.addEventListener('error', (e) => w.__errs.push(String(e.message || e.error || 'err')));
    w.addEventListener('unhandledrejection', (e) => w.__errs.push(String(e.reason || 'rej')));
    w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    w.fetch = async () => ({ ok: true, status: 200, headers: { get: () => '' }, json: async () => ({}) });
  },
});

(async () => {
  const w = dom.window;
  await new Promise((r) => setTimeout(r, 80));

  const svg = w.document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('width', '640');
  svg.setAttribute('height', '360');
  const rect = w.document.createElementNS('http://www.w3.org/2000/svg', 'rect');
  rect.setAttribute('fill', 'var(--card)');
  svg.appendChild(rect);

  let mockCard = '" onclick="alert(1)';
  let mockFont = 'Bad" <script>& \'Font\'';
  w.getComputedStyle = () => ({
    getPropertyValue: (tok) => {
      if (tok === '--card') return mockCard;
      if (tok === '--font') return mockFont;
      return '';
    },
  });

  const maliciousResolved = w.RawKnowledgeDiagram.serializeResolvedSvg(svg);

  mockCard = 'rgb(250, 250, 250)';
  mockFont = '-apple-system, "SF Pro Text", sans-serif';
  const validResolved = w.RawKnowledgeDiagram.serializeResolvedSvg(svg);

  // Test PNG img.onerror revokes svgUrl and surfaces user feedback
  const createdUrls = [];
  const revokedUrls = [];
  const toasts = [];
  let capturedImg = null;
  let onErrorCalled = false;

  w.URL.createObjectURL = () => {
    const u = `blob:svg-export-${createdUrls.length + 1}`;
    createdUrls.push(u);
    return u;
  };
  w.URL.revokeObjectURL = (u) => { revokedUrls.push(u); };
  w.showToast = (msg) => { toasts.push(String(msg || '')); };
  w.Image = class MockImage {
    constructor() {
      capturedImg = this;
      this.onload = null;
      this.onerror = null;
    }
    set src(val) {
      this._src = val;
    }
    get src() {
      return this._src;
    }
  };

  const started = w.RawKnowledgeDiagram.exportDiagram(svg, 'png', 'test-diagram', {
    onError: () => { onErrorCalled = true; },
  });
  const revokedBeforeErr = revokedUrls.length;
  capturedImg.onerror(new Error('decode failed'));
  const revokedAfterErr = revokedUrls.slice();
  // Second onerror should be idempotent (single revoke)
  capturedImg.onerror(new Error('duplicate'));

  console.log(JSON.stringify({
    errs: w.__errs,
    maliciousXml: maliciousResolved.xml,
    validXml: validResolved.xml,
    started,
    createdUrls,
    revokedBeforeErr,
    revokedAfterErr,
    revokedFinalCount: revokedUrls.length,
    onErrorCalled,
    toasts,
  }));
  dom.window.close();
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
    res = _run_jsdom(tmp_path, "p0_1_svg_diagram", script)
    assert res["errs"] == []
    mal_xml = res["maliciousXml"]
    assert 'fill="Canvas"' in mal_xml
    assert "<script>" not in mal_xml
    assert 'onclick="alert(1)"' not in mal_xml
    assert "&lt;script&gt;&amp;" in mal_xml
    assert 'fill="rgb(250, 250, 250)"' in res["validXml"]
    assert res["started"] is True
    assert res["revokedBeforeErr"] == 0
    assert res["revokedAfterErr"] == res["createdUrls"]
    assert res["revokedFinalCount"] == 1
    assert res["onErrorCalled"] is True
    assert any("PNG" in t and "失败" in t for t in res["toasts"])


def test_wave3w_p0_2_and_p1_7_knowledge_page_race_lru_and_org_timers_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

let retry503Attempts = 0;
let slowAResolve = null;
let slowASignal = null;
let overviewPollCalls = 0;
let overviewDeferResolve = null;

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#knowledge',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(w) {
    w.__errs = [];
    w.addEventListener('error', (e) => w.__errs.push(String(e.message || e.error || 'err')));
    w.addEventListener('unhandledrejection', (e) => w.__errs.push(String(e.reason || 'rej')));
    w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    w.requestAnimationFrame = (fn) => setTimeout(() => fn(Date.now()), 0);
    w.cancelAnimationFrame = (id) => clearTimeout(id);
    w.fetch = async (url, opts) => {
      const u = String(url);
      if (u.startsWith('/api/v1/knowledge/vault/page')) {
        const sp = new URL('http://127.0.0.1' + u).searchParams;
        const p = sp.get('path') || '';
        if (p === 'wiki/nonjson-502.md') {
          return {
            ok: false,
            status: 502,
            headers: { get: () => '' },
            json: async () => { throw new SyntaxError('Unexpected token <'); },
          };
        }
        if (p === 'wiki/retry-503.md') {
          retry503Attempts += 1;
          if (retry503Attempts < 2) {
            return {
              ok: false,
              status: 503,
              headers: { get: (k) => (String(k).toLowerCase() === 'retry-after' ? '0' : '') },
              json: async () => ({ detail: 'database_busy' }),
            };
          }
          return {
            ok: true,
            status: 200,
            headers: { get: () => '' },
            json: async () => ({ rel_path: p, full_loaded: true, markdown: '# Recovered' }),
          };
        }
        if (p === 'wiki/slow-a.md') {
          slowASignal = opts && opts.signal ? opts.signal : null;
          return new Promise((resolve) => {
            slowAResolve = () => resolve({
              ok: true,
              status: 200,
              headers: { get: () => '' },
              json: async () => ({ rel_path: p, full_loaded: true, markdown: '# Stale A' }),
            });
          });
        }
        return {
          ok: true,
          status: 200,
          headers: { get: () => '' },
          json: async () => ({ rel_path: p, full_loaded: true, markdown: '# ' + p }),
        };
      }
      if (u.startsWith('/api/v1/knowledge/vault/overview')) {
        overviewPollCalls += 1;
        if (overviewDeferResolve === 'DEFER') {
          return new Promise((resolve) => {
            overviewDeferResolve = () => resolve({
              ok: true,
              status: 200,
              headers: { get: () => '' },
              json: async () => ({
                configured: true,
                pages: [],
                graph: { edges: [] },
                counts: { total: 0 },
                active_run: { action: 'ingest', started_at: Date.now() },
              }),
            });
          });
        }
        return {
          ok: true,
          status: 200,
          headers: { get: () => '' },
          json: async () => ({ configured: true, pages: [], graph: { edges: [] }, counts: { total: 0 } }),
        };
      }
      return { ok: true, status: 200, headers: { get: () => '' }, json: async () => ({}) };
    };
  },
});

(async () => {
  const w = dom.window;
  await new Promise((r) => setTimeout(r, 80));
  const STATE = w.eval('STATE');
  const KN_STATE = w.eval('KN_STATE');
  STATE.tab = 'knowledge';
  KN_STATE.vaultAvailable = true;
  KN_STATE.vaultOverview = { configured: true, pages: [], graph: { edges: [] }, counts: { total: 0 } };

  // 1. Non-JSON 502 must not throw SyntaxError
  const r502 = await w.loadVaultPageFull('wiki/nonjson-502.md');
  const err502 = KN_STATE.vaultPageError['wiki/nonjson-502.md'] || '';

  // 2. 503 Retry-After retries cleanly
  const r503 = await w.loadVaultPageFull('wiki/retry-503.md');

  // 3. Stale race: slow-a aborted by fast-b, late resolution of slow-a ignored
  const pA = w.loadVaultPageFull('wiki/slow-a.md');
  const pB = w.loadVaultPageFull('wiki/fast-b.md');
  const resB = await pB;
  const aAborted = Boolean(slowASignal && slowASignal.aborted);
  if (slowAResolve) slowAResolve();
  const resA = await pA;
  const staleACached = Boolean(KN_STATE.vaultPageCache['wiki/slow-a.md']);

  // 4. LRU cap at 60 entries
  w.eval('_knVaultPageCacheClear()');
  for (let i = 0; i < 60; i += 1) {
    await w.loadVaultPageFull(`wiki/p${i}.md`);
  }
  // Touch p0 (MRU) so p1..p5 get evicted when p60..p64 are loaded
  await w.loadVaultPageFull('wiki/p0.md');
  for (let i = 60; i < 65; i += 1) {
    await w.loadVaultPageFull(`wiki/p${i}.md`);
  }
  const cacheKeys = Object.keys(KN_STATE.vaultPageCache);
  const p0Kept = Boolean(KN_STATE.vaultPageCache['wiki/p0.md']);
  const p1Evicted = !KN_STATE.vaultPageCache['wiki/p1.md'];
  const p5Evicted = !KN_STATE.vaultPageCache['wiki/p5.md'];
  const p6Kept = Boolean(KN_STATE.vaultPageCache['wiki/p6.md']);

  // 5. Organizing timers: hidden-tab pause, overlap guard, and 10-min stall cap
  const intervalCbs = [];
  const origSetInterval = w.setInterval;
  const origClearInterval = w.clearInterval;
  const activeTimers = new Set();
  let nextTimerId = 1000;
  w.setInterval = (fn, ms) => {
    const id = ++nextTimerId;
    activeTimers.add(id);
    intervalCbs.push({ id, fn, ms });
    return id;
  };
  w.clearInterval = (id) => { activeTimers.delete(id); };

  let hiddenFlag = true;
  Object.defineProperty(w.document, 'hidden', { configurable: true, get: () => hiddenFlag });

  KN_STATE.vaultOverview = {
    configured: true,
    pages: [],
    graph: { edges: [] },
    counts: { total: 0 },
    active_run: { action: 'ingest', started_at: Date.now() },
  };
  overviewPollCalls = 0;
  w.eval('_knSyncOrganizingTimers(_knGetActiveOrganizing(KN_STATE.vaultOverview))');
  const pollEntry = intervalCbs.find((x) => x.ms === 2500);
  // Hidden tab: tick must NOT fetch
  await pollEntry.fn();
  const pollsWhileHidden = overviewPollCalls;

  // Visible tab with in-flight slow request: overlapping ticks must NOT double-fetch
  hiddenFlag = false;
  overviewDeferResolve = 'DEFER';
  const t1 = pollEntry.fn();
  const t2 = pollEntry.fn();
  const pollsDuringOverlap = overviewPollCalls;
  if (typeof overviewDeferResolve === 'function') overviewDeferResolve();
  await Promise.all([t1, t2]);

  // Stalled active_run (> 10 min) stops timers and surfaces stalled message
  const staleStartedAt = Date.now() - 11 * 60 * 1000;
  KN_STATE.vaultOverview = {
    configured: true,
    pages: [],
    graph: { edges: [] },
    counts: { total: 0 },
    active_run: { action: 'ingest', started_at: staleStartedAt },
  };
  w.eval('_knSyncOrganizingTimers(_knGetActiveOrganizing(KN_STATE.vaultOverview))');
  const timersAfterStall = activeTimers.size;
  const stalledMsg = (KN_STATE.vaultLastResult && KN_STATE.vaultLastResult.message) || '';
  const activeAfterStall = w.eval('_knGetActiveOrganizing(KN_STATE.vaultOverview)');

  w.setInterval = origSetInterval;
  w.clearInterval = origClearInterval;

  console.log(JSON.stringify({
    errs: w.__errs,
    r502,
    err502,
    retry503Attempts,
    r503Md: r503 && r503.markdown,
    aAborted,
    resA,
    resBMd: resB && resB.markdown,
    staleACached,
    cacheLen: cacheKeys.length,
    p0Kept,
    p1Evicted,
    p5Evicted,
    p6Kept,
    pollsWhileHidden,
    pollsDuringOverlap,
    timersAfterStall,
    stalledMsg,
    activeAfterStall,
  }));
  dom.window.close();
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
    res = _run_jsdom(tmp_path, "p0_2_p1_7_knowledge", script)
    assert res["errs"] == []
    assert res["r502"] is None
    assert "502" in res["err502"]
    assert res["retry503Attempts"] == 2
    assert res["r503Md"] == "# Recovered"
    assert res["aAborted"] is True
    assert res["resA"] is None
    assert res["resBMd"] == "# wiki/fast-b.md"
    assert res["staleACached"] is False
    assert res["cacheLen"] == 60
    assert res["p0Kept"] is True
    assert res["p1Evicted"] is True
    assert res["p5Evicted"] is True
    assert res["p6Kept"] is True
    assert res["pollsWhileHidden"] == 0
    assert res["pollsDuringOverlap"] == 1
    assert res["timersAfterStall"] == 0
    assert "10 分钟" in res["stalledMsg"]
    assert res["activeAfterStall"] is None


def test_wave3w_p0_3_forceatlas2_cap_overflow_badge_and_budget_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#knowledge',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(w) {
    w.__errs = [];
    w.addEventListener('error', (e) => w.__errs.push(String(e.message || e.error || 'err')));
    w.addEventListener('unhandledrejection', (e) => w.__errs.push(String(e.reason || 'rej')));
    w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    w.requestAnimationFrame = () => 1;
    w.cancelAnimationFrame = () => {};
    w.fetch = async () => ({ ok: true, status: 200, headers: { get: () => '' }, json: async () => ({}) });
  },
});

(async () => {
  const w = dom.window;
  await new Promise((r) => setTimeout(r, 80));

  const pages = [];
  const edges = [];
  for (let i = 0; i < 240; i += 1) {
    pages.push({
      rel_path: `wiki/${i < 5 ? 'maps' : 'concepts'}/node-${i}.md`,
      slug: `node-${i}`,
      title: `Node ${i}`,
      category: i < 5 ? 'map' : 'concept',
      summary: `Summary ${i}`,
      links: [],
    });
    if (i >= 5 && i < 200) {
      edges.push([i % 5, i]);
    }
  }
  const ov = {
    configured: true,
    storage: { name: 'Big Vault', path: '/tmp/big-vault' },
    counts: { maps: 5, concepts: 235, connections: 0, total: 240 },
    pages,
    graph: { edges },
    logs: [],
    pending_vault_files: [],
    raw_candidates: [],
  };

  // Mock performance.now to advance 10ms per call so sync 24ms budget cuts off early
  let fakeClock = 0;
  w.performance.now = () => { fakeClock += 10; return fakeClock; };

  const STATE = w.eval('STATE');
  const KN_STATE = w.eval('KN_STATE');
  STATE.tab = 'knowledge';
  KN_STATE.vaultAvailable = true;
  KN_STATE.vaultOverview = ov;
  KN_STATE.vaultViewMode = 'graph';
  KN_STATE.vaultSelectedPath = 'wiki/concepts/node-239.md';
  w.renderKnowledge();

  const atlasStats = w.eval('({ nodes: _KN_ATLAS.nodes.length, allPages: _KN_ATLAS.allPages.length, truncated: _KN_ATLAS.truncatedCount, remaining: _KN_ATLAS.remainingSettleIters, hasFocused: _KN_ATLAS.pages.some(p => p.rel_path === "wiki/concepts/node-239.md"), hasMap0: _KN_ATLAS.pages.some(p => p.rel_path === "wiki/maps/node-0.md") })');
  const badgeEl = w.document.querySelector('[data-kn-overflow-badge="1"]');
  const badgeText = badgeEl ? badgeEl.textContent.trim() : '';

  // Rendering a second time with the same off-screen selection must not
  // regenerate the 160-node layout. Use real physics across multiple frames.
  const atlas = w.eval('_KN_ATLAS');
  const firstNodes = atlas.nodes;
  w.renderKnowledge();
  const reusedLayout = firstNodes === atlas.nodes;
  const canvas = w.document.getElementById('knAtlasCanvas');
  const ctx = new Proxy({measureText: (t) => ({width: String(t).length * 7})},
    {get: (obj, key) => obj[key] ?? (() => {})});
  canvas.getContext = () => ctx;
  canvas.getBoundingClientRect = () => ({x:0, y:0, width:500, height:600, left:0, top:0});
  const focus = atlas.pages.findIndex((p) => p.rel_path === KN_STATE.vaultSelectedPath);
  w._knAtlasFlyTo(focus);
  const draw = w._knAtlasDrawFrame;
  let frames = 0;
  while (frames < 240 && draw()) frames++;
  const target = atlas.nodes[focus];
  const distance = Math.hypot(target.x * atlas.scale + atlas.panX, target.y * atlas.scale + atlas.panY);
  const focusedAfterSettle = distance < 1 && frames > 0 && frames < 240;

  // A change outside the first few notes, even with identical counts, is real.
  pages[239].title = 'Renamed at the end';
  edges[0] = [0, 239];
  const invalidated = w._knAtlasSyncData(ov) && atlas.allPages[239].title === pages[239].title
    && atlas.allPages[239]._deg === 1;
  w._knAtlasFlyTo(atlas.pages.findIndex((p) => p.rel_path === KN_STATE.vaultSelectedPath));
  canvas.dispatchEvent(new w.WheelEvent('wheel', {deltaY: 9, cancelable:true}));
  const afterWheel = [atlas.targetScale, atlas.targetPanX, atlas.targetPanY];
  for (let i = 0; i < 180 && draw(); i++) { /* finish settling */ }
  const manualPreserved = afterWheel[0] === atlas.targetScale &&
    afterWheel[1] === atlas.targetPanX && afterWheel[2] === atlas.targetPanY;

  // Switch to list mode and verify all 240 pages remain accessible
  KN_STATE.vaultViewMode = 'list';
  w.renderKnowledge();
  const listRowCount = w.document.querySelectorAll('#tab-knowledge .kn-atlas-list-row').length;

  console.log(JSON.stringify({
    errs: w.__errs,
    atlasStats,
    reusedLayout, focusedAfterSettle, distance, invalidated, manualPreserved,
    badgeText,
    listRowCount,
  }));
  dom.window.close();
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
    res = _run_jsdom(tmp_path, "p0_3_forceatlas2", script)
    assert res["errs"] == []
    st = res["atlasStats"]
    assert st["nodes"] == 160
    assert st["allPages"] == 240
    assert st["truncated"] == 80
    assert st["remaining"] > 0
    assert st["hasFocused"] is True
    assert st["hasMap0"] is True
    assert "160" in res["badgeText"] and "240" in res["badgeText"]
    assert res["listRowCount"] == 240
    assert res["reusedLayout"], res
    assert res["focusedAfterSettle"], res["distance"]
    assert res["invalidated"]
    assert res["manualPreserved"]


def test_wave3w_p1_5_onboarding_poll_leak_hidden_pause_and_tab_trap_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

const reply = (body, status = 200) => ({
  ok: status === 200, status, json: async () => body,
  headers: {get: k => k.toLowerCase() === 'retry-after' ? '0' : ''},
});
let starts = 0, progress = 0, scans = 0, writes = 0;
let run, readProgress, progressSignal;
let retryState = false, stateRetries = 0;
const docState = {completed:false, dismissed:false, should_auto_show:false, current_step:4, summary:{total_events:12}};
const accepted = () => reply({accepted:true, manual_request_id:'demo-current'});
const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#today', runScripts: 'dangerously', pretendToBeVisual: true,
  beforeParse(w) {
    w.__errs = [];
    w.addEventListener('error', e => w.__errs.push(String(e.message || e.error || 'err')));
    w.addEventListener('unhandledrejection', e => w.__errs.push(String(e.reason || 'rej')));
    w.matchMedia = () => ({ matches:false, addEventListener(){}, removeEventListener(){} });
    w.fetch = async (url, opts = {}) => {
      const u=String(url);
      if (u === '/api/v1/dream/run-now') {
        ++starts;
        assert.equal(opts.method,'POST');
        assert.deepEqual(JSON.parse(opts.body),{force:true,dry_run:false,goal:null});
        return run();
      }
      if (u === '/api/v1/dream/manual-progress') {
        ++progress;
        progressSignal = opts.signal;
        return readProgress();
      }
      if (u === '/api/v1/onboarding/state') {
        if (retryState && stateRetries++ === 0) return reply({},503);
        return reply(docState);
      }
      if (u.endsWith('/agent-memories/discover')) {
        ++scans;
        return reply({ok:true,sources:[{source_key:'demo',new_entry_count:1}]});
      }
      if (u.endsWith('/agent-memories/import') || u.endsWith('/telemetry/config')) ++writes;
      if (u.startsWith('/api/channels/status')) return reply({channels:[]});
      return reply({});
    };
  },
});

(async () => {
  const w=dom.window;
  const doc=w.document;
  const state=w.eval('ONBOARDING_STATE');
  const host=doc.getElementById('onboardingOverlay');
  const launch=doc.createElement('button');
  doc.body.appendChild(launch);
  const tick=()=>new Promise(resolve=>setTimeout(resolve,0));
  await new Promise(resolve=>setTimeout(resolve,80));
  const live=new Map();
  const intervals=new Set();
  const startInterval=w.setInterval.bind(w), stopInterval=w.clearInterval.bind(w);
  w.setInterval=(...args)=>{
    const id=startInterval(...args);
    intervals.add(id);
    return id;
  };
  w.clearInterval=id=>{intervals.delete(id);stopInterval(id)};
  const set=w.setTimeout.bind(w), clear=w.clearTimeout.bind(w);
  // Advance only the pending progress timer. An in-flight read cannot schedule its successor early.
  w.setTimeout=(fn,ms,...args)=>{
    const id=set(()=>{live.delete(id);fn(...args)},ms);
    live.set(id,fn);
    return id;
  };
  w.clearTimeout=id=>{live.delete(id);clear(id)};
  const advance=()=>{
    const id=state.extractPollTimer;
    const fn=live.get(id);
    assert.equal(typeof fn,'function');
    w.clearTimeout(id);
    return fn();
  };
  const stopped=()=>{
    assert.equal(intervals.size,0);
    assert.equal(live.size,0);
    assert.equal(state.extractPollTimer,null);
    assert.equal(state.extractRunning,false);
  };
  launch.focus();
  await w.openOnboardingOverlay(4);
  assert.equal(starts,0);
  assert.equal(scans,0);
  assert.equal(writes,0);
  assert.equal(host.contains(doc.activeElement),true);
  const click=()=>{
    const button=host.querySelector('[data-ob-action="run-first-extract"]');
    assert.ok(button && !button.disabled);
    button.click();
  };

  // Closing while a write is outstanding must not start a timer or update a reopened guide.
  let resolveRun;
  run=()=>new Promise(resolve=>{resolveRun=resolve});
  click();
  assert.equal(starts,1);
  w.closeOnboardingOverlay(false);
  assert.equal(doc.activeElement,launch);
  await w.openOnboardingOverlay(4);
  resolveRun(accepted());
  await tick();
  stopped();
  assert.match(state.extractStatusText,/核对上次/);
  assert.equal(progress,0);

  // Retrying a read is safe. A 503 or ambiguous acceptance of a write must never replay the request.
  retryState=true;
  await w.loadOnboardingState(true);
  assert.equal(stateRetries,2);
  retryState=false;
  run=()=>reply({},503);
  click();
  await tick();
  assert.equal(starts,2);
  stopped();
  assert.match(state.extractStatusText,/无法确认/);
  run=()=>reply({accepted:true});
  click();
  await tick();
  stopped();
  assert.match(state.extractStatusText,/回执/);
  assert.equal(starts,3);
  assert.equal(progress,0);

  // One agreed receipt, even with repeated activation. A hidden page must not fetch.
  run=accepted;
  click();
  await w._obRunFirstExtraction();
  await tick();
  assert.equal(starts,4);
  let hidden=true;
  Object.defineProperty(doc,'hidden',{configurable:true,get:()=>hidden});
  await advance();
  assert.equal(progress,0);
  hidden=false;
  let resolveRead;
  readProgress=()=>new Promise(resolve=>{resolveRead=resolve});
  const inFlight=advance();
  await tick();
  assert.equal(progress,1);
  assert.equal(live.has(state.extractPollTimer),false);
  resolveRead(reply({manual_request_id:'demo-current',running_now:true}));
  await inFlight;
  readProgress=()=>reply({manual_request_id:'demo-other',running_now:false,status:'succeeded',memories_added:99});
  await advance();
  stopped();
  assert.match(state.extractStatusText,/任务已变化/);
  assert.doesNotMatch(state.extractStatusText,/99/);

  // Only the selected run can report completion. An unavailable assistant has its own outcome.
  for (const [status,expected] of [['succeeded',/新增 2 条记忆、1 条决定/],['skipped_unconnected',/尚未连接整理助手/]]) {
    click();await tick();
    readProgress=()=>reply({manual_request_id:'demo-current',running_now:false,status,memories_added:2,decisions_added:1});
    await advance();
    stopped();
    assert.match(state.extractStatusText,expected);
  }
  assert.equal(starts,6);
  assert.equal(progress,4);
  assert.equal(writes,0);
  assert.equal(scans,0);

  // Tab and Shift+Tab must skip hidden controls and wrap within the active dialog.
  const buttons=Array.from(host.querySelectorAll('button:enabled, [href], input:enabled, select:enabled, textarea:enabled, [tabindex="0"]'))
    .filter(el=>el.tabIndex>=0 && !el.closest('[hidden],.hidden,[inert],[aria-hidden="true"]'));
  assert.ok(buttons.length>=2);
  const first=buttons[0], last=buttons[buttons.length-1];
  host.insertAdjacentHTML('beforeend','<div hidden><button>Hidden</button></div>');
  function wrap(from,to,shiftKey) {
    from.focus();
    const key=new w.KeyboardEvent('keydown',{key:'Tab',shiftKey,bubbles:true,cancelable:true});
    doc.dispatchEvent(key);
    assert.ok(key.defaultPrevented);
    assert.equal(doc.activeElement,to);
  }
  wrap(last,first,false);
  wrap(first,last,true);
  wrap(host.querySelector('.ob-h1'),last,true);

  // Explicit discovery does not select a source or start import. Close cancels pending reads.
  await w._obDiscoverAgentMemories(true);
  assert.equal(scans,1);
  assert.equal(Object.keys(state.agentImport.selected).length,0);
  assert.equal(writes,0);
  click();await tick();
  readProgress=()=>new Promise(resolve=>{resolveRead=resolve});
  const outstanding=advance();
  await tick();
  w.closeOnboardingOverlay(false);
  assert.equal(progressSignal.aborted,true);
  resolveRead(reply({manual_request_id:'demo-current',running_now:true}));
  await outstanding;
  stopped();
  assert.equal(doc.activeElement,launch);
  await w.openOnboardingOverlay(4);
  click();await tick();
  const pending=state.extractPollTimer;
  assert.ok(live.has(pending));
  w.closeOnboardingOverlay(false);
  assert.ok(!live.has(pending));
  stopped();
  assert.equal(starts,8);
  assert.equal(progress,5);
  assert.equal(writes,0);
  w.setInterval=startInterval;
  w.clearInterval=stopInterval;
  w.setTimeout=set;
  w.clearTimeout=clear;
  console.log(JSON.stringify({errs:w.__errs,starts,progress,scans,writes}));
  w.close();
})().catch(e=>{console.error(e);process.exit(1)});
"""
    res = _run_jsdom(tmp_path, "p1_5_onboarding", script)
    assert res == {"errs": [], "starts": 8, "progress": 5, "scans": 1, "writes": 0}


def test_wave3w_p1_6_skills_forced_reload_stale_race_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

let skillFetchCount = 0;
let req1Resolve = null;
let req1Signal = null;
let req2Resolve = null;
let retry503Count = 0;

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#agents',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(w) {
    w.__errs = [];
    w.addEventListener('error', (e) => w.__errs.push(String(e.message || e.error || 'err')));
    w.addEventListener('unhandledrejection', (e) => w.__errs.push(String(e.reason || 'rej')));
    w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    w.fetch = async (url, opts) => {
      const u = String(url);
      if (u === '/api/v1/skills') {
        skillFetchCount += 1;
        if (skillFetchCount === 1) {
          req1Signal = opts && opts.signal ? opts.signal : null;
          return new Promise((resolve) => {
            req1Resolve = () => resolve({
              ok: true,
              status: 200,
              headers: { get: () => '' },
              json: async () => ({ items: [{ id: 'stale-skill', name: 'Stale' }] }),
            });
          });
        }
        if (skillFetchCount === 2) {
          return new Promise((resolve) => {
            req2Resolve = () => resolve({
              ok: true,
              status: 200,
              headers: { get: () => '' },
              json: async () => ({ items: [{ id: 'fresh-skill', name: 'Fresh' }] }),
            });
          });
        }
        retry503Count += 1;
        if (retry503Count === 1) {
          return {
            ok: false,
            status: 503,
            headers: { get: (k) => (String(k).toLowerCase() === 'retry-after' ? '0' : '') },
            json: async () => ({ detail: 'database_busy' }),
          };
        }
        return {
          ok: true,
          status: 200,
          headers: { get: () => '' },
          json: async () => ({ items: [{ id: 'recovered-skill', name: 'Recovered' }] }),
        };
      }
      return { ok: true, status: 200, headers: { get: () => '' }, json: async () => ({}) };
    };
  },
});

(async () => {
  const w = dom.window;
  await new Promise((r) => setTimeout(r, 80));
  skillFetchCount = 0;

  const SKILLS_CENTER_STATE = w.eval('SKILLS_CENTER_STATE');

  const p1 = w.loadSkillsLibrary(false);
  const p2 = w.loadSkillsLibrary(true);
  const req1Aborted = Boolean(req1Signal && req1Signal.aborted);

  // Even if req1 resolves BEFORE req2, req1 must NOT flip loading=false or clobber items
  req1Resolve();
  await p1;
  const loadingWhileReq2Pending = SKILLS_CENTER_STATE.loading;
  const itemsAfterStaleResolve = SKILLS_CENTER_STATE.items.map((x) => x.id);

  req2Resolve();
  await p2;
  const loadingAfterReq2 = SKILLS_CENTER_STATE.loading;
  const itemsAfterFreshResolve = SKILLS_CENTER_STATE.items.map((x) => x.id);

  // 503 Retry-After retry on forced reload
  await w.loadSkillsLibrary(true);
  const itemsAfter503Retry = SKILLS_CENTER_STATE.items.map((x) => x.id);

  console.log(JSON.stringify({
    errs: w.__errs,
    req1Aborted,
    loadingWhileReq2Pending,
    itemsAfterStaleResolve,
    loadingAfterReq2,
    itemsAfterFreshResolve,
    retry503Count,
    itemsAfter503Retry,
  }));
  dom.window.close();
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
    res = _run_jsdom(tmp_path, "p1_6_skills_race", script)
    assert res["errs"] == []
    assert res["req1Aborted"] is True
    assert res["loadingWhileReq2Pending"] is True
    assert res["itemsAfterStaleResolve"] == []
    assert res["loadingAfterReq2"] is False
    assert res["itemsAfterFreshResolve"] == ["fresh-skill"]
    assert res["retry503Count"] == 2
    assert res["itemsAfter503Retry"] == ["recovered-skill"]


def test_wave3w_p1_8_and_p2_10_vault_thumb_queue_lru_autofill_and_dropzone_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

let currentThumbInFlight = 0;
let maxThumbInFlight = 0;
let thumbTotalFetches = 0;
const thumbResolvers = [];
let autofillAttempts = 0;

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#vault',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(w) {
    w.__errs = [];
    w.addEventListener('error', (e) => w.__errs.push(String(e.message || e.error || 'err')));
    w.addEventListener('unhandledrejection', (e) => w.__errs.push(String(e.reason || 'rej')));
    w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    w.fetch = async (url) => {
      const u = String(url);
      if (u.startsWith('/api/vault/thumb/')) {
        thumbTotalFetches += 1;
        currentThumbInFlight += 1;
        if (currentThumbInFlight > maxThumbInFlight) maxThumbInFlight = currentThumbInFlight;
        return new Promise((resolve) => {
          thumbResolvers.push(() => {
            currentThumbInFlight -= 1;
            resolve({
              ok: true,
              status: 200,
              headers: { get: () => '' },
              blob: async () => new w.Blob(['img'], { type: 'image/png' }),
            });
          });
        });
      }
      if (u.startsWith('/api/vault/autofill/')) {
        autofillAttempts += 1;
        if (autofillAttempts === 1) {
          return {
            ok: false,
            status: 503,
            headers: { get: (k) => (String(k).toLowerCase() === 'retry-after' ? '0' : '') },
            json: async () => ({ detail: 'database_busy' }),
          };
        }
        return {
          ok: true,
          status: 200,
          headers: { get: () => '' },
          json: async () => ({ basic_fields: { full_name: 'Alice' }, tier_policy: {} }),
        };
      }
      return { ok: true, status: 200, headers: { get: () => '' }, json: async () => ({}) };
    };
  },
});

(async () => {
  const w = dom.window;
  await new Promise((r) => setTimeout(r, 80));

  let objSeq = 0;
  const revoked = [];
  w.URL.createObjectURL = () => `blob:thumb-${++objSeq}`;
  w.URL.revokeObjectURL = (u) => { revoked.push(u); };

  const STATE = w.eval('STATE');
  STATE.tab = 'vault';
  STATE.vault = { initialized: true, unlocked: true, owner_session_valid: true, records: [] };
  STATE.vaultSubject = 'self';

  // 1. Concurrency cap <= 4 across 10 visible thumbnails
  const host = w.document.getElementById('tab-vault');
  host.innerHTML = Array.from({ length: 10 }, (_, i) =>
    `<img class="vault-att-thumb-img" data-v-thumb-id="att_${i}" data-v-thumb-url="/api/vault/thumb/${i}" />`
  ).join('') + `<div id="autofillView"></div>`;

  w.eval('_hydrateVaultThumbnails()');
  const initialInFlight = currentThumbInFlight;
  while (thumbResolvers.length > 0) {
    const fn = thumbResolvers.shift();
    fn();
    await new Promise((r) => setTimeout(r, 15));
  }
  const hydratedImgs = Array.from(host.querySelectorAll('.vault-att-thumb-img')).filter((im) => im.getAttribute('src')).length;

  // 2. LRU cap at 80 entries revoking evicted blob URLs
  w.eval('_revokeAllVaultObjectUrls()');
  revoked.length = 0;
  for (let i = 0; i < 85; i += 1) {
    w.eval(`_vaultThumbCacheSet("lru_${i}", _createTrackedObjectUrl(new Blob(["x"])))`);
  }
  const thumbCacheSize = w.eval('_vaultThumbCache.size');
  const oldestEvicted = w.eval('!_vaultThumbCache.has("lru_0") && !_vaultThumbCache.has("lru_4") && _vaultThumbCache.has("lru_5")');
  const evictedRevokedCount = revoked.length;

  // 3. loadAutofillPreview uses _vaultFetchJson (503 Retry-After recovery)
  host.innerHTML = `<div id="autofillView"></div>`;
  await w.loadAutofillPreview();
  const autofillRendered = w.document.getElementById('autofillView').textContent.includes('Alice');

  // 4. .vault-dropzone Enter & Space keyboard activation
  STATE.showVaultForm = true;
  w.renderVault();
  const fileInp = w.document.getElementById('vaultFormFileInput');
  const dropzone = w.document.getElementById('vaultFormDropzone');
  let fileClickCount = 0;
  fileInp.click = () => { fileClickCount += 1; };
  dropzone.dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
  dropzone.dispatchEvent(new w.KeyboardEvent('keydown', { key: ' ', bubbles: true, cancelable: true }));

  console.log(JSON.stringify({
    errs: w.__errs,
    initialInFlight,
    maxThumbInFlight,
    thumbTotalFetches,
    hydratedImgs,
    thumbCacheSize,
    oldestEvicted,
    evictedRevokedCount,
    autofillAttempts,
    autofillRendered,
    fileClickCount,
  }));
  dom.window.close();
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
    res = _run_jsdom(tmp_path, "p1_8_vault", script)
    assert res["errs"] == []
    assert res["initialInFlight"] == 4
    assert res["maxThumbInFlight"] <= 4
    assert res["thumbTotalFetches"] == 10
    assert res["hydratedImgs"] == 10
    assert res["thumbCacheSize"] == 80
    assert res["oldestEvicted"] is True
    assert res["evictedRevokedCount"] == 5
    assert res["autofillAttempts"] == 2
    assert res["autofillRendered"] is True
    assert res["fileClickCount"] == 2


def test_wave3w_p2_9_and_p2_10_memory_graph_cap_and_knowledge_popover_esc_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#knowledge',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(w) {
    w.__errs = [];
    w.addEventListener('error', (e) => w.__errs.push(String(e.message || e.error || 'err')));
    w.addEventListener('unhandledrejection', (e) => w.__errs.push(String(e.reason || 'rej')));
    w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    w.requestAnimationFrame = () => 1;
    w.cancelAnimationFrame = () => {};
    w.fetch = async () => ({ ok: true, status: 200, headers: { get: () => '' }, json: async () => ({}) });
  },
});

(async () => {
  const w = dom.window;
  await new Promise((r) => setTimeout(r, 80));

  // 1. P2-9 memory_graph.js deterministic <= 180 nodes & <= 450 edges cap
  const bigNodes = [];
  const bigEdges = [];
  for (let i = 0; i < 250; i += 1) {
    bigNodes.push({
      id: `n_${String(i).padStart(3, '0')}`,
      node_kind: i % 3 === 0 ? 'episode' : (i % 3 === 1 ? 'raw' : 'memory'),
      label: `Node ${i}`,
      degree: 1,
    });
  }
  for (let i = 0; i < 249; i += 1) {
    bigEdges.push({ src: `n_${String(i).padStart(3, '0')}`, dst: `n_${String(i + 1).padStart(3, '0')}`, edge_kind: 'grounded_by', weight: 1 });
    bigEdges.push({ src: `n_${String(i).padStart(3, '0')}`, dst: `n_${String((i + 7) % 250).padStart(3, '0')}`, edge_kind: 'shared_entity', weight: 2 });
    bigEdges.push({ src: `n_${String(i).padStart(3, '0')}`, dst: `n_${String((i + 13) % 250).padStart(3, '0')}`, edge_kind: 'in_episode', weight: 3 });
  }
  // Give focus node n_249 high-weight edge so it must survive cap
  bigEdges.push({ src: 'n_249', dst: 'n_000', edge_kind: 'grounded_by', weight: 99 });

  const g1 = w.RawMemoryGraph.computeLayout({ mode: 'flow', focus_id: 'n_249', nodes: bigNodes, edges: bigEdges });
  const g2 = w.RawMemoryGraph.computeLayout({ mode: 'flow', focus_id: 'n_249', nodes: bigNodes, edges: bigEdges });
  const deterministic = JSON.stringify(g1.nodes.map((n) => n.id)) === JSON.stringify(g2.nodes.map((n) => n.id))
    && JSON.stringify(g1.edges.map((e) => e.id)) === JSON.stringify(g2.edges.map((e) => e.id));
  const focusPreserved = g1.nodes.some((n) => n.id === 'n_249');
  const heavyFocusEdgeKept = g1.edges.some((e) => e.src === 'n_249' && e.dst === 'n_000');

  // 2. P2-10 knowledge.js Escape dismissal + focus restoration on all 3 role="dialog" popovers
  const STATE = w.eval('STATE');
  const KN_STATE = w.eval('KN_STATE');
  STATE.tab = 'knowledge';
  KN_STATE.vaultAvailable = true;
  KN_STATE.vaultOverview = {
    configured: true,
    storage: { name: 'My Vault', path: '/tmp/v' },
    counts: { total: 0 },
    pages: [],
    graph: { edges: [] },
    logs: [],
    pending_vault_files: [],
    raw_candidates: [],
  };
  w.renderKnowledge();

  // Popover 1: Vault inbox dialog
  w.document.querySelector('[data-kn-action="vault-toggle-inbox"]').click();
  const inboxOpened = Boolean(w.document.querySelector('.kn-inbox-pop[role="dialog"]'));
  w.document.querySelector('.kn-inbox-pop').focus();
  w.document.querySelector('.kn-inbox-pop').dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
  const inboxClosed = !KN_STATE.vaultShowInbox && !w.document.querySelector('.kn-inbox-pop');
  const inboxFocusRestored = w.document.activeElement && w.document.activeElement.dataset.knAction === 'vault-toggle-inbox';

  // Popover 2: Vault settings dialog (with focus inside an <input>)
  w.document.querySelector('[data-kn-action="toggle-settings"]').click();
  const vSettingsOpened = Boolean(w.document.querySelector('.kn-settings-pop[role="dialog"]'));
  const pathInp = w.document.getElementById('knVaultCfgPath');
  pathInp.focus();
  pathInp.dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
  const vSettingsClosed = !KN_STATE.showSettings && !w.document.querySelector('.kn-settings-pop');
  const vSettingsFocusRestored = w.document.activeElement && w.document.activeElement.dataset.knAction === 'toggle-settings';

  // Popover 3: Legacy knowledge cards settings dialog (with focus inside an <input>)
  KN_STATE.vaultAvailable = false;
  KN_STATE.vaultOverview = null;
  w.renderKnowledge();
  w.document.querySelector('[data-kn-action="toggle-settings"]').click();
  const legacySettingsOpened = Boolean(w.document.querySelector('.kn-settings-pop[role="dialog"]'));
  const idleInp = w.document.getElementById('knCfgIdle');
  idleInp.focus();
  idleInp.dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
  const legacySettingsClosed = !KN_STATE.showSettings && !w.document.querySelector('.kn-settings-pop');
  const legacySettingsFocusRestored = w.document.activeElement && w.document.activeElement.dataset.knAction === 'toggle-settings';

  console.log(JSON.stringify({
    errs: w.__errs,
    graphNodes: g1.nodes.length,
    graphEdges: g1.edges.length,
    graphTruncated: g1.truncated,
    graphClientCapped: Boolean(g1.stats && g1.stats.client_capped),
    deterministic,
    focusPreserved,
    heavyFocusEdgeKept,
    inboxOpened,
    inboxClosed,
    inboxFocusRestored,
    vSettingsOpened,
    vSettingsClosed,
    vSettingsFocusRestored,
    legacySettingsOpened,
    legacySettingsClosed,
    legacySettingsFocusRestored,
  }));
  dom.window.close();
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
    res = _run_jsdom(tmp_path, "p2_9_p2_10_graph_and_a11y", script)
    assert res["errs"] == []
    assert res["graphNodes"] == 180
    assert res["graphEdges"] <= 450
    assert res["graphTruncated"] is True
    assert res["graphClientCapped"] is True
    assert res["deterministic"] is True
    assert res["focusPreserved"] is True
    assert res["heavyFocusEdgeKept"] is True
    assert res["inboxOpened"] is True
    assert res["inboxClosed"] is True
    assert res["inboxFocusRestored"] is True
    assert res["vSettingsOpened"] is True
    assert res["vSettingsClosed"] is True
    assert res["vSettingsFocusRestored"] is True
    assert res["legacySettingsOpened"] is True
    assert res["legacySettingsClosed"] is True
    assert res["legacySettingsFocusRestored"] is True


def test_onboarding_import_close_reopen_needs_rescan_without_replaying_write(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const assert = require('node:assert/strict');
const {JSDOM} = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));
const reply = (body) => ({ok:true,status:200,json:async()=>body,headers:{get:()=>''}});
let scans=0, imports=0, finish;
const dom = new JSDOM(payload.html, {
  url:'http://127.0.0.1:8765/#today', runScripts:'dangerously', pretendToBeVisual:true,
  beforeParse(w) {
    w.matchMedia = () => ({matches:false, addEventListener(){},removeEventListener(){}});
    w.fetch = async (url) => {
      const u=String(url);
      if (u.startsWith('/api/channels/status')) return reply({channels:[]});
      if (u.endsWith('/onboarding/state')) return reply({should_auto_show:false,current_step:4,summary:{}});
      if (u.endsWith('/agent-memories/discover')) {
        scans++;
        return reply({sources:[{title:'Demo',source_key:'demo',new_entry_count:1}]});
      }
      if (u.endsWith('/agent-memories/import')) {
        imports++;
        return new Promise(resolve=>{finish=resolve;});
      }
      return reply({});
    };
  },
});
(async()=>{
  const w = dom.window;
  await new Promise(r=>setTimeout(r,80));
  const state=w.eval('ONBOARDING_STATE');
  const host=w.document.getElementById('onboardingOverlay');
  const button=()=>host.querySelector('[data-ob-action="import-agent-memories"]');
  const scan=()=>host.querySelector('[data-ob-action="rescan-agent-memories"]');
  await w.openOnboardingOverlay(4);
  for (const success of [true, false]) {
    await w._obDiscoverAgentMemories(true);
    assert.equal(button().disabled,true);
    host.querySelector('[data-ob-imp-source="demo"]').click();
    const pending=w._obImportSelectedAgentMemories();
    assert.ok(finish);
    w.closeOnboardingOverlay(false);
    await w.openOnboardingOverlay(4);
    assert.equal(button().disabled,true);
    assert.equal(scan().disabled,true);
    const before=scans;
    finish(reply(success ? {ok:true,summary:{added:1}} : {ok:false,error:'old-detail'}));
    await pending;
    assert.equal(scans,before);
    assert.equal(scan().disabled,false);
    assert.equal(button().disabled,true);
    assert.equal(host.textContent.includes('old-detail'),false);
    assert.match(host.textContent,success ? /上次导入完成/ : /未能确认上次导入结果/);
    assert.match(host.textContent,/请重新扫描/);
    assert.equal(host.querySelector('[data-ob-imp-source="demo"]').disabled,true);
    assert.equal(Object.keys(state.agentImport.selected).length,0);
    await w._obImportSelectedAgentMemories();
    finish=null;
  }
  w.closeOnboardingOverlay(false);
  w.close();
  console.log(JSON.stringify({scans,imports}));
})().catch(e=>{console.error(e);process.exit(1)});
"""
    assert _run_jsdom(tmp_path, "import_reopen", script) == {"scans": 2, "imports": 2}
