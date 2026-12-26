"""Wave 3Z-1 Workbench UI Cold-Load P0 & Remaining JS Hardening Regression Suite.

Covers all 7 items from #714 / Wave 3Z-1:
1. [P0] `knowledge.js`: cold-load `/#knowledge` `AbortController` + `skipRender: true` deadlock
        eliminated (status badge skips active knowledge/in-flight overview, `loadKnowledgeVaultOverview`
        dedups background/skipRender requests for the same query, `loadKnowledge` never clobbers
        active Knowledge Atlas with empty legacy fallback).
2. [P2] `workbench.css`: `@media (max-width: 860px) .kn-atlas-stage` height adjusted to
        `min-height: 460px; height: max(460px, calc(100dvh - 184px));` so the floating dock stays
        above the 844px mobile fold.
3. [P1] `debug.js`: `safeDomId` + `esc` on fidelity/omission note `<input id>` & lookups,
        checked `fetchJsonChecked` routing + `try/catch` on `submitVerdict` / `saveQueryRating`,
        and `reqSeq` + `AbortController` on `runDebugQuery`.
4. [P1] `agents_plugins.js`: `reqSeq` + `AbortController` + open-state check on
        `openClientInjectionPreview`, `reqSeq` guard on `prefetchSubscribedRegistries`,
        and full JSON `fetch()` migration to `_apFetchJson` / `fetchJsonChecked`.
5. [P1] `today.js`: `pendingForce` + `reqSeq` coalescing on `loadDreamControlStatus`,
        `loadContextHealth`, and `loadConnectOverview`, plus full JSON `fetch()` migration.
6. [P1] `todos.js`: `api()` preserves `AbortError` instead of masking cancellations as offline,
        honors HTTP 503 `Retry-After`, encodes lead IDs in URL paths, and escapes `data-group`.
7. [P1] `channels.js` & `memory_atlas.js`: voice backfill poll generation token / `document.hidden`
        pause / max-duration cutoff, `loadBrowserRecent` `reqSeq` + `AbortController`, deterministic
        `<= 60` LRU caps on `rawFullTextCache`, `maFullTextCache`, and `maProvenanceCache`,
        non-JSON 502/503 resilience in `_maOpenProfileReview`, and full JSON `fetch()` migration.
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
    "debug.js",
    "agents_plugins.js",
    "today.js",
    "todos.js",
    "channels.js",
    "memory_atlas.js",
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


def test_wave3z_static_syntax_raw_fetch_audit_and_mobile_css() -> None:
    node_bin = shutil.which("node")
    assert node_bin, "node binary required"

    inline_re = re.compile(r"\bon(?:click|change|input|keydown|dblclick)\s*=", re.IGNORECASE)
    raw_fetch_re = re.compile(r"\bfetch\s*\(")

    for fn in _TARGET_JS_FILES:
        path = _ASSETS_DIR / fn
        chk = subprocess.run([node_bin, "--check", str(path)], capture_output=True, text=True, timeout=10.0)
        assert chk.returncode == 0, f"Syntax error in {fn}: {chk.stderr}"
        src = path.read_text(encoding="utf-8")
        assert not inline_re.search(src), f"Unexpected inline event handler in {fn}"
        fetch_lines = [ln for ln in src.splitlines() if raw_fetch_re.search(ln)]
        assert len(fetch_lines) == 1, (
            f"{fn}: expected exactly 1 raw fetch() fallback line, got {len(fetch_lines)}: {fetch_lines}"
        )

    # Verify Item 2 mobile CSS adjustment after base `.kn-atlas-stage` declaration
    css_src = (_ASSETS_DIR / "workbench.css").read_text(encoding="utf-8")
    base_stage_idx = css_src.find(".kn-atlas-stage {")
    assert base_stage_idx > 0
    mobile_rule_re = re.compile(
        r"@media\s*\(max-width:\s*860px\)\s*\{[\s\S]*?\.kn-atlas-stage\s*\{[\s\S]*?min-height:\s*460px;[\s\S]*?height:\s*max\(460px,\s*calc\(100dvh\s*-\s*184px\)\)",
    )
    assert mobile_rule_re.search(css_src, pos=base_stage_idx) is not None, (
        "Missing updated @media (max-width: 860px) .kn-atlas-stage 184px height rule"
    )
    assert "calc(100dvh - 150px)" not in css_src


def test_wave3z_jsdom_boot_safe_without_fetch(tmp_path: Path) -> None:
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
  await w.loadKnowledgeStatusBadge();
  await w.loadKnowledge();
  await w.loadDreamControlStatus(true);
  await w.loadContextHealth(true);
  await w.loadConnectOverview(true);
  await w.loadContextHealthForPlugins();
  await w.prefetchSubscribedRegistries(true);
  await w.loadBrowserRecent();
  await w._maLoadMdIndex({ silent: true });
  await new Promise((r) => setTimeout(r, 40));
  console.log(JSON.stringify({ errs: w.__errs }));
  dom.window.close();
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
    res = _run_jsdom(tmp_path, "w3z_no_fetch", script)
    assert res["errs"] == []


def test_wave3z_p0_coldload_knowledge_deadlock_regression_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

let overviewFetchCount = 0;
let overviewAbortCount = 0;
let legacySearchCount = 0;
let slowOverviewResolve = null;

const vaultPages = [
  { rel_path: 'wiki/alpha.md', display_path: 'wiki/alpha.md', slug: 'alpha', title: 'Alpha Concept', category: 'concept', summary: 'Alpha summary', links: ['wiki/beta.md'], backlinks: [] },
  { rel_path: 'wiki/beta.md', display_path: 'wiki/beta.md', slug: 'beta', title: 'Beta Concept', category: 'concept', summary: 'Beta summary', links: [], backlinks: ['wiki/alpha.md'] },
  { rel_path: 'wiki/map.md', display_path: 'wiki/map.md', slug: 'map', title: 'Topic Map', category: 'map', summary: 'Map summary', links: ['wiki/alpha.md'], backlinks: [] },
];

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
    if (w.HTMLCanvasElement) {
      w.HTMLCanvasElement.prototype.getContext = () => ({
        save() {}, restore() {}, scale() {}, translate() {}, clearRect() {},
        beginPath() {}, closePath() {}, moveTo() {}, lineTo() {}, arc() {},
        fill() {}, stroke() {}, fillRect() {}, strokeRect() {}, fillText() {},
        setLineDash() {}, measureText: (t) => ({ width: String(t || '').length * 7 }),
      });
    }
    w.fetch = async (url, opts) => {
      const u = String(url);
      const signal = opts && opts.signal;
      const ok = (obj) => ({
        ok: true, status: 200, headers: { get: () => '' }, json: async () => obj,
      });
      if (u.startsWith('/api/v1/knowledge/status')) {
        // Fast response (5ms), mirroring live server behavior that triggered P0 race
        await new Promise((r) => setTimeout(r, 5));
        return ok({ vault: { configured: true, total_pages: 3, vault_name: 'Personal Vault' } });
      }
      if (u.startsWith('/api/v1/knowledge/vault/overview')) {
        overviewFetchCount += 1;
        return new Promise((resolve, reject) => {
          const onAbort = () => {
            overviewAbortCount += 1;
            const err = new Error('Aborted');
            err.name = 'AbortError';
            reject(err);
          };
          if (signal && signal.aborted) {
            onAbort();
            return;
          }
          if (signal && typeof signal.addEventListener === 'function') {
            signal.addEventListener('abort', onAbort, { once: true });
          }
          if (u.includes('q=defer-prefetch')) {
            slowOverviewResolve = () => {
              if (signal && typeof signal.removeEventListener === 'function') {
                signal.removeEventListener('abort', onAbort);
              }
              resolve(ok({
                configured: true,
                vault_name: 'Personal Vault',
                pages: vaultPages,
                graph: { edges: [{ source: 'wiki/alpha.md', target: 'wiki/beta.md', weight: 1 }] },
                counts: { total: 3 },
              }));
            };
            return;
          }
          setTimeout(() => {
            if (signal && signal.aborted) return;
            if (signal && typeof signal.removeEventListener === 'function') {
              signal.removeEventListener('abort', onAbort);
            }
            resolve(ok({
              configured: true,
              vault_name: 'Personal Vault',
              pages: vaultPages,
              graph: { edges: [{ source: 'wiki/alpha.md', target: 'wiki/beta.md', weight: 1 }] },
              counts: { total: 3 },
            }));
          }, 45);
        });
      }
      if (u.startsWith('/api/v1/knowledge/search')) {
        legacySearchCount += 1;
        return ok({ items: [], total: 0 });
      }
      if (u.startsWith('/api/v1/knowledge/candidates')) {
        return ok({ items: [] });
      }
      return ok({});
    };
  },
});

(async () => {
  const w = dom.window;
  const doc = w.document;
  // Concurrently invoke status badge during cold-load boot to recreate #714 race
  await new Promise((r) => setTimeout(r, 12));
  const badgePromise = w.loadKnowledgeStatusBadge();
  const skipPrefetchPromise = w.loadKnowledgeVaultOverview({ skipRender: true });
  await Promise.all([badgePromise, skipPrefetchPromise]);
  await new Promise((r) => setTimeout(r, 120));

  const tabKn = doc.getElementById('tab-knowledge');
  const coldHasCanvas = Boolean(doc.getElementById('knAtlasCanvas'));
  const coldHasEmptyLegacy = (tabKn ? tabKn.textContent : '').includes('还没有知识图卡');
  const KN_STATE = w.eval('KN_STATE');
  const STATE = w.eval('STATE');
  const coldPagesCount = (KN_STATE.vaultOverview && Array.isArray(KN_STATE.vaultOverview.pages))
    ? KN_STATE.vaultOverview.pages.length
    : 0;
  const coldAborts = overviewAbortCount;
  const coldLegacyHits = legacySearchCount;

  // Scenario B: Background prefetch started on #today, then user switches to #knowledge mid-flight
  STATE.tab = 'today';
  KN_STATE.vaultOverview = null;
  KN_STATE.vaultQuery = 'defer-prefetch';
  const todayPrefetch = w.loadKnowledgeVaultOverview({ skipRender: true, background: true });
  await new Promise((r) => setTimeout(r, 15));
  STATE.tab = 'knowledge';
  const navLoad = w.loadKnowledge();
  await new Promise((r) => setTimeout(r, 15));
  const abortsDuringNavReuse = overviewAbortCount;
  if (slowOverviewResolve) slowOverviewResolve();
  await Promise.all([todayPrefetch, navLoad]);
  await new Promise((r) => setTimeout(r, 40));
  const navHasCanvas = Boolean(doc.getElementById('knAtlasCanvas'));
  const navHasEmptyLegacy = (tabKn ? tabKn.textContent : '').includes('还没有知识图卡');

  console.log(JSON.stringify({
    errs: w.__errs,
    coldHasCanvas,
    coldHasEmptyLegacy,
    coldPagesCount,
    coldAborts,
    coldLegacyHits,
    overviewFetchCount,
    abortsDuringNavReuse,
    navHasCanvas,
    navHasEmptyLegacy,
  }));
  dom.window.close();
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
    res = _run_jsdom(tmp_path, "w3z_p0_coldload_knowledge", script)
    assert res["errs"] == []
    assert res["coldHasCanvas"] is True
    assert res["coldHasEmptyLegacy"] is False
    assert res["coldPagesCount"] == 3
    assert res["coldAborts"] == 0
    assert res["coldLegacyHits"] == 0
    assert res["abortsDuringNavReuse"] == 0
    assert res["navHasCanvas"] is True
    assert res["navHasEmptyLegacy"] is False


def test_wave3z_p1_debug_dom_id_escape_checked_mutations_and_query_race_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

let verdictMode = '500';
let ratingMode = '403';
let rating503Count = 0;
let slowQueryResolve = null;
let slowQuerySignal = null;
let lastAdjudicateBody = null;

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#debug',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(w) {
    w.__errs = [];
    w.__toasts = [];
    w.addEventListener('error', (e) => w.__errs.push(String(e.message || e.error || 'err')));
    w.addEventListener('unhandledrejection', (e) => w.__errs.push(String(e.reason || 'rej')));
    w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    w.fetch = async (url, opts) => {
      const u = String(url);
      const ok = (obj) => ({
        ok: true, status: 200, headers: { get: () => '' }, json: async () => obj, text: async () => JSON.stringify(obj),
      });
      if (u.startsWith('/api/debug/adjudicate')) {
        lastAdjudicateBody = JSON.parse((opts && opts.body) || '{}');
        if (verdictMode === '500') {
          return { ok: false, status: 500, headers: { get: () => '' }, json: async () => ({ detail: 'db_locked' }) };
        }
        return ok({ ok: true });
      }
      if (u.startsWith('/api/debug/query-feedback')) {
        if (ratingMode === '403') {
          return { ok: false, status: 403, headers: { get: () => '' }, json: async () => ({ detail: 'owner_required' }) };
        }
        if (ratingMode === '503-then-ok') {
          rating503Count += 1;
          if (rating503Count === 1) {
            return {
              ok: false, status: 503,
              headers: { get: (k) => (String(k).toLowerCase() === 'retry-after' ? '0' : '') },
              json: async () => ({ detail: 'busy' }),
            };
          }
          return ok({ ok: true });
        }
        return ok({ ok: true });
      }
      if (u.startsWith('/api/debug/query')) {
        const body = JSON.parse((opts && opts.body) || '{}');
        if (body.query === 'slow-query-1') {
          slowQuerySignal = opts && opts.signal ? opts.signal : null;
          return new Promise((resolve) => {
            slowQueryResolve = () => resolve(ok({
              query: 'slow-query-1', project: null, latency_ms: 99,
              pack: { approx_tokens: 10, max_tokens: 2500, cacheable_prefix_ratio: 0.5, rendered_markdown: 'STALE' },
              raw_search_hits: [],
            }));
          });
        }
        return ok({
          query: body.query, project: body.project, latency_ms: 12,
          pack: { approx_tokens: 50, max_tokens: 2500, cacheable_prefix_ratio: 0.8, rendered_markdown: 'FRESH' },
          raw_search_hits: [],
        });
      }
      return ok({});
    };
  },
});

(async () => {
  const w = dom.window;
  const doc = w.document;
  await new Promise((r) => setTimeout(r, 80));
  w.showToast = (m) => w.__toasts.push(String(m || ''));
  w.reloadAll = async () => {};
  const STATE = w.eval('STATE');
  STATE.tab = 'debug';
  STATE.debugSub = 'memory';
  STATE.memSub = 'fidelity';
  STATE.overview = {
    projects: [],
    fidelity: {
      avg_claim_support_rate: 1, total_claims_checked: 1, total_unsupported_claims: 0,
      durability_hygiene_rate: 1, total_noise_flags: 0, avg_episode_signal_coverage: 1,
      items: [{
        item_kind: 'decision', item_id: 'bad" onclick="evil()', status: 'active',
        project: 'p1', topic_or_title: 't1', statement: 's1', claim_support_rate: 1,
        evidence_ids: [], evidence_quotes: [],
      }],
      episode_omissions: [{
        episode_id: 'ep1', title: 'ep', project: 'p1', coverage_rate: 0.5,
        covered_high_signal_turns: 1, high_signal_human_turns: 2,
        omitted_turns: [{ raw_id: 'om" autofocus="1', source: 'chat', quote: 'hello', exchange_window: [] }],
      }],
    },
    adjudications: { total_adjudicated: 0, query_feedback_count: 0, latest_by_key: {} },
  };
  w.renderFidelityDebug();
  const fidHasInjectedAttr = Boolean(doc.querySelector('#tab-debug-fidelity input[onclick]'));
  const fidBtn = doc.querySelector('[data-action="submit-verdict"]');
  const fidNoteId = fidBtn ? fidBtn.dataset.noteId : '';
  const fidInput = fidNoteId ? doc.getElementById(fidNoteId) : null;
  if (fidInput) fidInput.value = 'checked-note-fidelity';

  // Omissions sub-view check
  STATE.memSub = 'omissions';
  w.renderFidelityDebug();
  const omHasInjectedAttr = Boolean(doc.querySelector('#tab-debug-fidelity input[autofocus]'));
  const omBtn = doc.querySelector('[data-action="submit-verdict"]');
  const omNoteId = omBtn ? omBtn.dataset.noteId : '';
  const omInput = omNoteId ? doc.getElementById(omNoteId) : null;

  // Re-render fidelity so fidInput is in DOM and test submitVerdict failure vs success
  STATE.memSub = 'fidelity';
  w.renderFidelityDebug();
  doc.getElementById(fidNoteId).value = 'checked-note-fidelity';
  w.__toasts = [];
  verdictMode = '500';
  await w.submitVerdict('decision', 'bad" onclick="evil()', 'accurate', fidNoteId, 'p1', 't1');
  const verdictFailToasts = w.__toasts.slice();

  w.__toasts = [];
  verdictMode = 'ok';
  await w.submitVerdict('decision', 'bad" onclick="evil()', 'accurate', fidNoteId, 'p1', 't1');
  const verdictOkToasts = w.__toasts.slice();

  // Query race: slow-query-1 aborted by fast-query-2
  w.renderQuery();
  doc.getElementById('qInput').value = 'slow-query-1';
  const pSlow = w.runDebugQuery();
  doc.getElementById('qInput').value = 'fast-query-2';
  const pFast = w.runDebugQuery();
  await pFast;
  const slowAborted = Boolean(slowQuerySignal && slowQuerySignal.aborted);
  if (slowQueryResolve) slowQueryResolve();
  await pSlow;
  const finalQuery = STATE.lastQuery ? STATE.lastQuery.query : '';

  // saveQueryRating 403 must NOT falsely show saved toast; 503 Retry-After retries cleanly
  w.__toasts = [];
  ratingMode = '403';
  await w.saveQueryRating('good');
  const ratingFailToasts = w.__toasts.slice();

  w.__toasts = [];
  ratingMode = '503-then-ok';
  await w.saveQueryRating('good');
  const ratingRetryToasts = w.__toasts.slice();

  console.log(JSON.stringify({
    errs: w.__errs,
    fidHasInjectedAttr,
    fidNoteFound: Boolean(fidInput),
    omHasInjectedAttr,
    omNoteFound: Boolean(omInput),
    lastAdjudicateNote: lastAdjudicateBody ? lastAdjudicateBody.note : '',
    verdictFailToasts,
    verdictOkToasts,
    slowAborted,
    finalQuery,
    ratingFailToasts,
    ratingRetryToasts,
    rating503Count,
  }));
  dom.window.close();
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
    res = _run_jsdom(tmp_path, "w3z_p1_debug", script)
    assert res["errs"] == []
    assert res["fidHasInjectedAttr"] is False
    assert res["fidNoteFound"] is True
    assert res["omHasInjectedAttr"] is False
    assert res["omNoteFound"] is True
    assert res["lastAdjudicateNote"] == "checked-note-fidelity"
    assert any("保存裁决失败" in t for t in res["verdictFailToasts"])
    assert not any("已保存人工裁决" in t for t in res["verdictFailToasts"])
    assert any("已保存人工裁决" in t for t in res["verdictOkToasts"])
    assert res["slowAborted"] is True
    assert res["finalQuery"] == "fast-query-2"
    assert any("保存评分失败" in t for t in res["ratingFailToasts"])
    assert not any("eval/human_queries.jsonl" in t for t in res["ratingFailToasts"])
    assert res["rating503Count"] == 2
    assert any("eval/human_queries.jsonl" in t for t in res["ratingRetryToasts"])


def test_wave3z_p1_agents_plugins_modal_and_registry_races_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

let claudeResolve = null;
let claudeSignal = null;
let regCallIdx = 0;
const regResolvers = [];
let enable503Count = 0;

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
      const ok = (obj) => ({ ok: true, status: 200, headers: { get: () => '' }, json: async () => obj });
      if (u.includes('/injection-preview')) {
        if (u.includes('/claude/')) {
          claudeSignal = opts && opts.signal ? opts.signal : null;
          return new Promise((resolve) => {
            claudeResolve = () => resolve(ok({ client_id: 'claude', files: [{ name: 'CLAUDE.md', content: 'claude-stale' }] }));
          });
        }
        return ok({ client_id: 'cursor', files: [{ name: '.cursorrules', content: 'cursor-fresh' }] });
      }
      if (u.startsWith('/api/plugins/registries/catalog')) {
        const myIdx = ++regCallIdx;
        return new Promise((resolve) => {
          regResolvers.push(() => resolve(ok({ items: [{ id: 'p-' + myIdx }] })));
        });
      }
      if (u.includes('/api/plugins/demo.p/enable')) {
        enable503Count += 1;
        if (enable503Count === 1) {
          return {
            ok: false, status: 503,
            headers: { get: (k) => (String(k).toLowerCase() === 'retry-after' ? '0' : '') },
            json: async () => ({ detail: 'busy' }),
          };
        }
        return ok({ ok: true });
      }
      return ok({});
    };
  },
});

(async () => {
  const w = dom.window;
  await new Promise((r) => setTimeout(r, 80));
  w.reloadAll = async () => {};
  const chub = w.eval('_getChubState()');
  const STATE = w.eval('STATE');

  // 1. Open injection preview for claude, close modal mid-fetch -> must NOT re-open when fetch finishes
  const p1 = w.openClientInjectionPreview('claude');
  w.closeClientInjectionPreview();
  const abortedOnClose = Boolean(claudeSignal && claudeSignal.aborted);
  if (claudeResolve) claudeResolve();
  await p1;
  const previewAfterClose = chub.injectionPreview;

  // 2. Open claude (slow), then immediately switch to cursor (fast) -> claude must NOT overwrite cursor
  claudeResolve = null;
  claudeSignal = null;
  const pSlow = w.openClientInjectionPreview('claude');
  const pFast = w.openClientInjectionPreview('cursor');
  await pFast;
  const abortedOnSwitch = Boolean(claudeSignal && claudeSignal.aborted);
  if (claudeResolve) claudeResolve();
  await pSlow;
  const previewClientAfterSwitch = chub.injectionPreview ? chub.injectionPreview.clientId : null;

  // 3. Overlapping prefetchSubscribedRegistries: earlier finish must NOT clear pluginCatalogLoading mid-refresh
  STATE.plugins = { registries: [{ url: 'https://example.invalid/reg.json' }] };
  STATE.pluginRegistryCatalogs = {};
  const r1 = w.prefetchSubscribedRegistries(true);
  const r2 = w.prefetchSubscribedRegistries(true);
  regResolvers[0]();
  await r1;
  const stillLoadingAfterFirst = Boolean(STATE.pluginCatalogLoading);
  regResolvers[1]();
  await r2;
  const loadingAfterSecond = Boolean(STATE.pluginCatalogLoading);
  const finalCatalogItem = STATE.pluginRegistryCatalogs['https://example.invalid/reg.json']?.items?.[0]?.id || '';

  // 4. 503 Retry-After via _apFetchJson
  await w.togglePluginEnabled('demo.p', true);

  console.log(JSON.stringify({
    errs: w.__errs,
    abortedOnClose,
    previewAfterClose,
    abortedOnSwitch,
    previewClientAfterSwitch,
    stillLoadingAfterFirst,
    loadingAfterSecond,
    finalCatalogItem,
    enable503Count,
  }));
  dom.window.close();
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
    res = _run_jsdom(tmp_path, "w3z_p1_agents_plugins", script)
    assert res["errs"] == []
    assert res["abortedOnClose"] is True
    assert res["previewAfterClose"] is None
    assert res["abortedOnSwitch"] is True
    assert res["previewClientAfterSwitch"] == "cursor"
    assert res["stillLoadingAfterFirst"] is True
    assert res["loadingAfterSecond"] is False
    assert res["finalCatalogItem"] == "p-2"
    assert res["enable503Count"] == 2


def test_wave3z_p1_today_force_coalescing_and_503_retry_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

let dreamCfgCalls = 0;
let dreamCfgRelease1 = null;
let healthCalls = 0;
let healthRelease1 = null;
let connectCalls = 0;
let connectRelease1 = null;
let pulse503Calls = 0;

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#today',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(w) {
    w.__errs = [];
    w.addEventListener('error', (e) => w.__errs.push(String(e.message || e.error || 'err')));
    w.addEventListener('unhandledrejection', (e) => w.__errs.push(String(e.reason || 'rej')));
    w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    w.fetch = async (url) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, headers: { get: () => '' }, json: async () => obj });
      if (u === '/api/v1/dream/config' && w.__testActive) {
        dreamCfgCalls += 1;
        if (dreamCfgCalls === 1) {
          return new Promise((resolve) => {
            dreamCfgRelease1 = () => resolve(ok({ enabled: false, version: 1, running_now: false }));
          });
        }
        return ok({ enabled: true, version: 2, running_now: false });
      }
      if (u === '/api/v2/context/health' && w.__testActive) {
        healthCalls += 1;
        if (healthCalls === 1) {
          return new Promise((resolve) => {
            healthRelease1 = () => resolve(ok({ dimensions: { freshness: 1 }, version: 1 }));
          });
        }
        return ok({ dimensions: { freshness: 2 }, version: 2 });
      }
      if (u === '/api/v1/connect/overview' && w.__testActive) {
        connectCalls += 1;
        if (connectCalls === 1) {
          return new Promise((resolve) => {
            connectRelease1 = () => resolve(ok({ ok: true, local: { connected: 1 }, version: 1 }));
          });
        }
        return ok({ ok: true, local: { connected: 2 }, version: 2 });
      }
      if (u === '/api/v1/today/pulse' && w.__testActive) {
        pulse503Calls += 1;
        if (pulse503Calls === 1) {
          return {
            ok: false, status: 503,
            headers: { get: (k) => (String(k).toLowerCase() === 'retry-after' ? '0' : '') },
            json: async () => ({ detail: 'busy' }),
          };
        }
        return ok({ ok: true, retried: true });
      }
      return ok({});
    };
  },
});

(async () => {
  const w = dom.window;
  await new Promise((r) => setTimeout(r, 120));
  w.__testActive = true;

  const DREAM = w.eval('DREAM_CTRL_STATE');
  const HEALTH = w.eval('CONTEXT_HEALTH_STATE');
  const CONNECT = w.eval('CONNECT_HUB_STATE');
  const PULSE = w.eval('TODAY_PULSE_STATE');
  DREAM.loaded = false; DREAM.loading = false; DREAM.pendingForce = false; DREAM.data = null;
  HEALTH.loaded = false; HEALTH.loading = false; HEALTH.pendingForce = false; HEALTH.data = null;
  CONNECT.loaded = false; CONNECT.loading = false; CONNECT.pendingForce = false; CONNECT.overview = null;
  PULSE.loaded = false; PULSE.loading = false; PULSE.pendingForce = false; PULSE.data = null;

  // 1. Coalescing force=true while boot poll in flight for all three loaders
  const pDream = w.loadDreamControlStatus(false);
  const pHealth = w.loadContextHealth(false);
  const pConnect = w.loadConnectOverview(false);
  await new Promise((r) => setTimeout(r, 15));

  // Post-mutation force=true arrives while boot polls are still in flight
  w.loadDreamControlStatus(true);
  w.loadContextHealth(true);
  w.loadConnectOverview(true);

  if (dreamCfgRelease1) dreamCfgRelease1();
  if (healthRelease1) healthRelease1();
  if (connectRelease1) connectRelease1();
  await Promise.all([pDream, pHealth, pConnect]);
  await new Promise((r) => setTimeout(r, 60));

  // 2. Pulse 503 Retry-After retry via _todayFetchJson
  PULSE.loaded = false; PULSE.loading = false; PULSE.data = null;
  pulse503Calls = 0;
  await w.loadTodayPulse(true);

  console.log(JSON.stringify({
    errs: w.__errs,
    dreamCfgCalls,
    dreamVersion: DREAM.data ? DREAM.data.version : null,
    healthCalls,
    healthVersion: HEALTH.data ? HEALTH.data.version : null,
    connectCalls,
    connectVersion: CONNECT.overview ? CONNECT.overview.version : null,
    pulse503Calls,
    pulseRetried: Boolean(PULSE.data && PULSE.data.retried),
  }));
  dom.window.close();
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
    res = _run_jsdom(tmp_path, "w3z_p1_today", script)
    assert res["errs"] == []
    assert res["dreamCfgCalls"] == 2
    assert res["dreamVersion"] == 2
    assert res["healthCalls"] == 2
    assert res["healthVersion"] == 2
    assert res["connectCalls"] == 2
    assert res["connectVersion"] == 2
    assert res["pulse503Calls"] == 2
    assert res["pulseRetried"] is True


def test_wave3z_p1_todos_abort_503_and_encoding_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

let todosListAttempts = 0;
let compareAborted = false;
const fetchedUrls = [];

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#todos',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(w) {
    w.__errs = [];
    w.addEventListener('error', (e) => w.__errs.push(String(e.message || e.error || 'err')));
    w.addEventListener('unhandledrejection', (e) => w.__errs.push(String(e.reason || 'rej')));
    w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    w.fetch = async (url, opts) => {
      const u = String(url);
      fetchedUrls.push(u);
      const ok = (obj) => ({ ok: true, status: 200, headers: { get: () => '' }, json: async () => obj });
      if (u === '/api/todos' || u.startsWith('/api/todos?')) {
        todosListAttempts += 1;
        if (todosListAttempts === 1) {
          return {
            ok: false, status: 503,
            headers: { get: (k) => (String(k).toLowerCase() === 'retry-after' ? '0' : '') },
            json: async () => ({ detail: 'database_busy' }),
          };
        }
        return ok({ items: [], more: false, counts: {}, freshness: 'fresh' });
      }
      if (u === '/api/todos/sources/compare') {
        return new Promise((_resolve, reject) => {
          const sig = opts && opts.signal;
          const onAbort = () => {
            compareAborted = true;
            const err = new Error('Aborted');
            err.name = 'AbortError';
            reject(err);
          };
          if (sig && sig.aborted) { onAbort(); return; }
          if (sig && typeof sig.addEventListener === 'function') sig.addEventListener('abort', onAbort, { once: true });
        });
      }
      if (u === '/api/todos/coverage') {
        return ok({ channels: [], capture_windows: [], summary: {} });
      }
      if (u.startsWith('/api/todos/batches')) {
        return ok({ items: [], total: 0 });
      }
      if (u.startsWith('/api/todos/leads?')) {
        return ok({
          total: 1,
          counts: { missed: 1 },
          offset: 0,
          items: [{
            key: 'lead/a?b#c',
            project: 'proj',
            source: 'ai_chat',
            role: 'self',
            at: Date.now(),
            reason: 'missed',
            text: 'sample lead text',
          }],
        });
      }
      if (u.startsWith('/api/todos/leads/lead%2Fa%3Fb%23c')) {
        if (u.endsWith('/flag')) {
          return ok({ id: 't_flagged_1' });
        }
        return ok({ source: 'ai_chat', t_start: Date.now(), id: 'e1', revision: 1, text: 'raw lead body', next_offset: 0 });
      }
      return ok({});
    };
  },
});

(async () => {
  const w = dom.window;
  const doc = w.document;
  await new Promise((r) => setTimeout(r, 150));

  const root = doc.getElementById('tab-todos');
  const noticeEl = root.querySelector('#td-notice');
  const bootNoticeText = noticeEl ? noticeEl.textContent : '';

  // Trigger leads modal with a malicious group name and inspect/flag lead key containing / ? #
  const toolsBtn = root.querySelector('[data-td="tools"]');
  if (toolsBtn) toolsBtn.click();
  await new Promise((r) => setTimeout(r, 20));

  // Inject a leads trigger button with special group attribute to test inspect + chooseLead escaping
  const fakeBtn = doc.createElement('button');
  fakeBtn.setAttribute('data-td', 'leads');
  fakeBtn.setAttribute('data-group', 'grp" onclick="evil()');
  fakeBtn.setAttribute('data-offset', '0');
  root.appendChild(fakeBtn);
  fakeBtn.click();
  await new Promise((r) => setTimeout(r, 60));

  // Click lead-raw -> triggers inspect({ lead: 'lead/a?b#c', group: 'grp" onclick="evil()', offset: 0 })
  const rawBtn = root.querySelector('[data-td="lead-raw"]');
  if (rawBtn) rawBtn.click();
  await new Promise((r) => setTimeout(r, 60));
  const dlg = root.querySelector('dialog');
  const inspectBackBtn = dlg ? dlg.querySelector('.td-dfoot [data-td="leads"]') : null;
  const inspectHasUnescapedAttr = Boolean(dlg && dlg.querySelector('.td-dfoot [onclick]'));
  const inspectGroupPreserved = inspectBackBtn ? inspectBackBtn.dataset.group === 'grp" onclick="evil()' : false;

  // Reopen leads and click lead-pick -> chooseLead -> lead-add -> flagLead
  fakeBtn.click();
  await new Promise((r) => setTimeout(r, 60));
  const pickBtn = root.querySelector('[data-td="lead-pick"]');
  if (pickBtn) pickBtn.click();
  await new Promise((r) => setTimeout(r, 40));
  const chooseBackBtn = dlg ? dlg.querySelector('.td-dfoot [data-td="leads"]') : null;
  const chooseHasUnescapedAttr = Boolean(dlg && dlg.querySelector('.td-dfoot [onclick]'));
  const chooseGroupPreserved = chooseBackBtn ? chooseBackBtn.dataset.group === 'grp" onclick="evil()' : false;
  const addBtn = root.querySelector('[data-td="lead-add"]');
  if (addBtn) addBtn.click();
  await new Promise((r) => setTimeout(r, 60));

  // Trigger compareSource and abort immediately by clicking back ("coverage")
  const cmpBtn = doc.createElement('button');
  cmpBtn.setAttribute('data-td', 'compare');
  cmpBtn.setAttribute('data-collector', 'clipboard');
  cmpBtn.setAttribute('data-days', '7');
  root.appendChild(cmpBtn);
  cmpBtn.click();
  await new Promise((r) => setTimeout(r, 25));
  const backBtn = root.querySelector('dialog [data-td="coverage"]');
  if (backBtn) backBtn.click();
  await new Promise((r) => setTimeout(r, 60));
  const afterAbortText = (dlg ? dlg.textContent : '') + ' ' + (noticeEl ? noticeEl.textContent : '');
  const maskedOfflineAfterAbort = afterAbortText.includes('无法连接本机服务');

  console.log(JSON.stringify({
    errs: w.__errs,
    todosListAttempts,
    bootNoticeText,
    inspectHasUnescapedAttr,
    inspectGroupPreserved,
    chooseHasUnescapedAttr,
    chooseGroupPreserved,
    hasEncodedInspectUrl: fetchedUrls.some((u) => u.startsWith('/api/todos/leads/lead%2Fa%3Fb%23c?answer=false')),
    hasEncodedFlagUrl: fetchedUrls.includes('/api/todos/leads/lead%2Fa%3Fb%23c/flag'),
    compareAborted,
    maskedOfflineAfterAbort,
  }));
  dom.window.close();
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
    res = _run_jsdom(tmp_path, "w3z_p1_todos", script)
    assert res["errs"] == []
    assert res["todosListAttempts"] >= 2
    assert "无法连接本机服务" not in res["bootNoticeText"]
    assert res["inspectHasUnescapedAttr"] is False
    assert res["inspectGroupPreserved"] is True
    assert res["chooseHasUnescapedAttr"] is False
    assert res["chooseGroupPreserved"] is True
    assert res["hasEncodedInspectUrl"] is True
    assert res["hasEncodedFlagUrl"] is True
    assert res["compareAborted"] is True
    assert res["maskedOfflineAfterAbort"] is False


def test_wave3z_p1_channels_and_memory_atlas_poll_lru_race_and_nonjson_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

let browserRecentSlowResolve = null;
let browserRecentSlowSignal = null;
let browserRecentCall = 0;
let reviewGetMode = '502-html';
let reviewPostMode = '502-html';
let backfillFetchCount = 0;
let backfillDeferResolve = null;

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#channels',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(w) {
    w.__errs = [];
    w.addEventListener('error', (e) => w.__errs.push(String(e.message || e.error || 'err')));
    w.addEventListener('unhandledrejection', (e) => w.__errs.push(String(e.reason || 'rej')));
    w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    w.fetch = async (url, opts) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, headers: { get: () => '' }, json: async () => obj });
      if (u.startsWith('/api/channels/browser/recent')) {
        browserRecentCall += 1;
        if (browserRecentCall === 1) {
          browserRecentSlowSignal = opts && opts.signal ? opts.signal : null;
          return new Promise((resolve) => {
            browserRecentSlowResolve = () => resolve(ok({ items: [{ id: 'stale-br' }] }));
          });
        }
        return ok({ items: [{ id: 'fresh-br' }] });
      }
      if (u.startsWith('/api/channels/source/event/') && u.includes('/full')) {
        const id = decodeURIComponent(u.split('/event/')[1].split('/full')[0]);
        return ok({ text: 'full-body-' + id, total_chars: 120 });
      }
      if (u.startsWith('/api/memory/provenance/')) {
        const id = decodeURIComponent(u.split('/provenance/')[1].split('?')[0]);
        return ok({ target_id: id, episodes: [], evidence_groups: [] });
      }
      if (u === '/api/channels/voice/icloud-backfill') {
        backfillFetchCount += 1;
        if (backfillDeferResolve === 'DEFER') {
          return new Promise((resolve) => {
            backfillDeferResolve = () => resolve(ok({ running: true, processed: 1, requested: 10 }));
          });
        }
        return ok({ running: true, processed: backfillFetchCount, requested: 10 });
      }
      if (u.startsWith('/api/memory/profile-review')) {
        const method = (opts && opts.method) || 'GET';
        if (method === 'GET') {
          if (reviewGetMode === '502-html') {
            return {
              ok: false, status: 502, headers: { get: () => '' },
              json: async () => { throw new SyntaxError('Unexpected token <'); },
            };
          }
          return ok({
            can_confirm: true,
            fingerprint: 'fp1',
            evidence: [{ source: 'ai_chat', actor: 'self', time: Date.now(), text: 'hello' }],
            fields: [{ label: 'Name', value: 'Val' }],
          });
        }
        if (reviewPostMode === '502-html') {
          return {
            ok: false, status: 502, headers: { get: () => '' },
            json: async () => { throw new SyntaxError('Unexpected token <'); },
          };
        }
        return ok({ ok: true });
      }
      return ok({});
    };
  },
});

(async () => {
  const w = dom.window;
  const doc = w.document;
  await new Promise((r) => setTimeout(r, 80));
  w.renderChannels = () => {};
  w.renderMemory = () => {};
  w.loadMemoryLibrary = async () => {};
  w.loadWarehouse = async () => {};
  w._renderWarehouseConfigModal = () => {};
  const STATE = w.eval('STATE');

  // 1. loadBrowserRecent reqSeq + AbortController
  const pBr1 = w.loadBrowserRecent();
  const pBr2 = w.loadBrowserRecent();
  await pBr2;
  const brSlowAborted = Boolean(browserRecentSlowSignal && browserRecentSlowSignal.aborted);
  if (browserRecentSlowResolve) browserRecentSlowResolve();
  await pBr1;
  const finalBrowserRecentId = STATE.browserRecent?.[0]?.id || '';

  // 2. Deterministic LRU <= 60 on STATE.rawFullTextCache (channels.js)
  STATE.rawFullTextCache = {};
  for (let i = 1; i <= 75; i++) {
    await w.loadRawEventFullText('raw_' + i);
  }
  const rawCacheSize = Object.keys(STATE.rawFullTextCache).length;
  const rawHasOldest = Object.prototype.hasOwnProperty.call(STATE.rawFullTextCache, 'raw_1');
  const rawHasNewest = Object.prototype.hasOwnProperty.call(STATE.rawFullTextCache, 'raw_75');

  // 3. Deterministic LRU <= 60 on STATE.maFullTextCache (memory_atlas.js)
  STATE.maRedactPreview = false;
  STATE.maFullTextCache = {};
  STATE.maFullTextLoading = {};
  for (let i = 1; i <= 75; i++) {
    await w._maLoadRawFullText('ma_raw_' + i);
  }
  const maFullSize = Object.keys(STATE.maFullTextCache).length;
  const maFullHasOldest = Object.prototype.hasOwnProperty.call(STATE.maFullTextCache, 'ma_raw_1');
  const maFullHasNewest = Object.prototype.hasOwnProperty.call(STATE.maFullTextCache, 'ma_raw_75');

  // 4. Deterministic LRU <= 60 on STATE.maProvenanceCache (memory_atlas.js)
  STATE.maProvenanceCache = {};
  for (let i = 1; i <= 75; i++) {
    await w.loadMemoryProvenance('memory', 'mem_' + i, { force: true });
  }
  const maProvSize = Object.keys(STATE.maProvenanceCache).length;
  const maProvHasOldest = Object.keys(STATE.maProvenanceCache).some((k) => k.includes('mem_1:'));
  const maProvHasNewest = Object.keys(STATE.maProvenanceCache).some((k) => k.includes('mem_75:'));

  // 5. Voice backfill poll: generation token + document.hidden pause + max duration cutoff
  let hiddenFlag = false;
  Object.defineProperty(doc, 'hidden', { configurable: true, get: () => hiddenFlag });
  const origSetTimeout = w.setTimeout;
  const scheduledCallbacks = [];
  w.setTimeout = (fn, ms) => {
    if (ms === 1800) {
      const id = scheduledCallbacks.length + 1;
      scheduledCallbacks.push({ id, fn, cleared: false, fired: false });
      return id;
    }
    return origSetTimeout(fn, ms);
  };
  w.clearTimeout = (id) => {
    const hit = scheduledCallbacks.find((x) => x.id === id);
    if (hit) hit.cleared = true;
  };

  STATE.warehouseConfigSource = 'voice';
  STATE.voiceBackfill = { running: true };
  backfillDeferResolve = 'DEFER';
  w._scheduleVoiceBackfillPoll();
  const firstTimer = scheduledCallbacks[scheduledCallbacks.length - 1];
  firstTimer.fired = true;
  const pollRun1 = firstTimer.fn();
  await new Promise((r) => origSetTimeout(r, 10));
  // Close & reopen modal mid-fetch -> generation increments
  w._stopVoiceBackfillPoll();
  w._scheduleVoiceBackfillPoll();
  const activeTimersAfterReopen = scheduledCallbacks.filter((x) => !x.cleared && !x.fired).length;
  // Old fetch resolves -> must NOT spawn a second poll chain
  if (typeof backfillDeferResolve === 'function') backfillDeferResolve();
  await pollRun1;
  const activeTimersAfterStaleResolve = scheduledCallbacks.filter((x) => !x.cleared && !x.fired).length;

  // document.hidden pauses scheduling
  w._stopVoiceBackfillPoll();
  hiddenFlag = true;
  const beforeHiddenCount = scheduledCallbacks.length;
  w._scheduleVoiceBackfillPoll();
  const timersAddedWhileHidden = scheduledCallbacks.length - beforeHiddenCount;

  // Max duration cutoff stops polling
  hiddenFlag = false;
  w._stopVoiceBackfillPoll();
  w._scheduleVoiceBackfillPoll();
  w.eval('_whVoiceBackfillPollStartedAt = Date.now() - (_WH_VOICE_BACKFILL_POLL_MAX_MS + 1000)');
  const expiredTimer = scheduledCallbacks[scheduledCallbacks.length - 1];
  const fetchesBeforeCutoff = backfillFetchCount;
  await expiredTimer.fn();
  const fetchesAfterCutoff = backfillFetchCount;
  w._stopVoiceBackfillPoll();
  w.setTimeout = origSetTimeout;

  // 6. _maOpenProfileReview non-JSON 502 HTML resilience (GET + POST)
  const anchorBtn = doc.createElement('button');
  anchorBtn.dataset.kind = 'self';
  anchorBtn.dataset.key = 'self';
  doc.body.appendChild(anchorBtn);
  if (w.HTMLDialogElement && !w.HTMLDialogElement.prototype.showModal) {
    w.HTMLDialogElement.prototype.showModal = function() { this.open = true; };
    w.HTMLDialogElement.prototype.close = function() { this.open = false; this.dispatchEvent(new w.Event('close')); };
  }
  reviewGetMode = '502-html';
  await w._maOpenProfileReview(anchorBtn);
  const get502Dialog = doc.querySelector('dialog.ma-review-dialog');
  const get502Text = get502Dialog ? (get502Dialog.querySelector('.ma-review-content')?.textContent || '') : '';
  if (get502Dialog && get502Dialog.open) get502Dialog.close();

  reviewGetMode = 'ok';
  reviewPostMode = '502-html';
  await w._maOpenProfileReview(anchorBtn);
  const post502Dialog = doc.querySelector('dialog.ma-review-dialog');
  let post502ErrText = '';
  if (post502Dialog) {
    const cb = post502Dialog.querySelector('input[type="checkbox"]');
    if (cb) {
      cb.checked = true;
      cb.dispatchEvent(new w.Event('change', { bubbles: true }));
    }
    const form = post502Dialog.querySelector('form');
    if (form) form.dispatchEvent(new w.Event('submit', { bubbles: true, cancelable: true }));
    await new Promise((r) => origSetTimeout(r, 40));
    post502ErrText = post502Dialog.querySelector('.ma-review-error')?.textContent || '';
    if (post502Dialog.open) post502Dialog.close();
  }

  console.log(JSON.stringify({
    errs: w.__errs,
    brSlowAborted,
    finalBrowserRecentId,
    rawCacheSize,
    rawHasOldest,
    rawHasNewest,
    maFullSize,
    maFullHasOldest,
    maFullHasNewest,
    maProvSize,
    maProvHasOldest,
    maProvHasNewest,
    activeTimersAfterReopen,
    activeTimersAfterStaleResolve,
    timersAddedWhileHidden,
    fetchesBeforeCutoff,
    fetchesAfterCutoff,
    get502Text,
    post502ErrText,
  }));
  dom.window.close();
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
    res = _run_jsdom(tmp_path, "w3z_p1_channels_atlas", script)
    assert res["errs"] == []
    assert res["brSlowAborted"] is True
    assert res["finalBrowserRecentId"] == "fresh-br"
    assert res["rawCacheSize"] == 60
    assert res["rawHasOldest"] is False
    assert res["rawHasNewest"] is True
    assert res["maFullSize"] == 60
    assert res["maFullHasOldest"] is False
    assert res["maFullHasNewest"] is True
    assert res["maProvSize"] == 60
    assert res["maProvHasOldest"] is False
    assert res["maProvHasNewest"] is True
    assert res["activeTimersAfterReopen"] == 1
    assert res["activeTimersAfterStaleResolve"] == 1
    assert res["timersAddedWhileHidden"] == 0
    assert res["fetchesAfterCutoff"] == res["fetchesBeforeCutoff"]
    assert res["get502Text"] and "SyntaxError" not in res["get502Text"]
    assert res["post502ErrText"] and "SyntaxError" not in res["post502ErrText"]
