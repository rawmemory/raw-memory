"""Wave 3Q-6 Workbench Frontend Resilience, Auto-Dark Sync, Async Stale-Fetch Guards & Security Hygiene tests.

Covers all 6 findings from #468:
- P1-1: Shared `fetchJsonChecked(url, opts)` honoring HTTP 503 `Retry-After` (bounded & abortable),
        eliminating all 20 blind `.then(r => r.json())` calls and preserving last-good `STATE.*`.
- P1-2: `window.matchMedia("(prefers-color-scheme: dark)")` `change` listener (with `.addListener` fallback)
        re-firing `applyTheme()` + `rm:themechange` when `STATE.theme === "system"` so Warehouse sunburst,
        sparklines, `#themeBtn`, and Knowledge Atlas repaint on OS Light <-> Dark transitions.
- P1-3: Monotonic `reqSeq` / `AbortController` stale-fetch guards across Timeline, Knowledge, Agents/Plugins,
        Connector Feeds, and Channel Session Preview + `document.hidden` pause & bounded cutoffs on
        `_startDreamPoll()` and `_ensureVaultPoll()`.
- P2-1: Strict `application/pdf` MIME + `%PDF-` magic-byte guard on Vault `previewModalFrame` (rejecting
        HTML/SVG/spoofed blobs while keeping PDF preview working in Chrome/Safari) + `safeExternalUrl()` &
        `rel="noopener noreferrer"` on `renderUpdateModal()` `release_url`.
- P2-2: Today right-rail copy parity: connected-but-idle vs unconnected `最近 Agent 调用`, plus truthful
        reconciliation of degraded (`status: "degraded"`) and missing-permission (`window` accessibility)
        sources so Today never claims `正常运转` / `N 个数据源采集正常` while sources are degraded.
- P2-3: Mobile `390px` active top-nav pill `scrollIntoView({ inline: "center", block: "nearest" })` on tab
        switch (safely guarded when `scrollIntoView` is undefined in JSDOM).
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
    "core.js",
    "vault.js",
    "agents_plugins.js",
    "channels.js",
    "knowledge.js",
    "today.js",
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


def test_wave3q_js_syntax_zero_inline_handlers_and_zero_blind_json() -> None:
    node_bin = shutil.which("node")
    assert node_bin, "node binary required"

    inline_re = re.compile(r"\bon(?:click|change|input|keydown|dblclick)\s*=", re.IGNORECASE)
    blind_json_re = re.compile(r"\.then\(\s*[a-zA-Z0-9_]+\s*=>\s*[a-zA-Z0-9_]+\.json\(\)\s*\)")

    for fn in _TARGET_JS_FILES:
        path = _ASSETS_DIR / fn
        chk = subprocess.run([node_bin, "--check", str(path)], capture_output=True, text=True, timeout=10.0)
        assert chk.returncode == 0, f"Syntax error in {fn}: {chk.stderr}"
        src = path.read_text(encoding="utf-8")
        assert not inline_re.search(src), f"Unexpected inline event handler in {fn}"
        assert not blind_json_re.search(src), f"Blind .then(r => r.json()) still present in {fn}"

    core_src = (_ASSETS_DIR / "core.js").read_text(encoding="utf-8")
    assert "async function fetchJsonChecked(" in core_src
    assert 'prefers-color-scheme: dark' in core_src
    assert 'safeExternalUrl(upd.release_url)' in core_src
    assert 'rel="noopener noreferrer"' in core_src
    assert 'inline: "center"' in core_src and 'block: "nearest"' in core_src

    vault_src = (_ASSETS_DIR / "vault.js").read_text(encoding="utf-8")
    assert '"application/pdf"' in vault_src
    assert "document.hidden" in vault_src

    today_src = (_ASSETS_DIR / "today.js").read_text(encoding="utf-8")
    assert "_DREAM_POLL_MAX_TICKS" in today_src
    assert "_DREAM_POLL_MAX_MS" in today_src
    assert "document.hidden" in today_src


def test_wave3q_p1_1_fetch_json_checked_retry_after_and_state_preservation_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

let mode = 'ok';
let retryProbeCalls = 0;
let abortProbeCalls = 0;
const toasts = [];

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
    w.confirm = () => true;
    w.fetch = async (url) => {
      const u = String(url);
      const ok = (obj) => ({
        ok: true,
        status: 200,
        headers: { get: () => '' },
        json: async () => obj,
      });
      const errResp = (status, detail, retryAfter) => ({
        ok: false,
        status,
        headers: { get: (k) => (String(k).toLowerCase() === 'retry-after' && retryAfter !== undefined ? String(retryAfter) : '') },
        json: async () => ({ detail, retryable: status === 503 }),
      });

      if (u === '/api/test/retry-503-then-ok') {
        retryProbeCalls += 1;
        if (retryProbeCalls < 3) return errResp(503, 'database_busy', '0');
        return ok({ recovered: true, attempt: retryProbeCalls });
      }
      if (u === '/api/test/retry-abort') {
        abortProbeCalls += 1;
        return errResp(503, 'database_busy', '2');
      }
      if (u === '/api/test/always-403') {
        return errResp(403, 'owner_auth_required');
      }

      if (mode === 'fail503') {
        return errResp(503, 'database_busy', '0');
      }
      if (mode === 'fail403') {
        return errResp(403, 'owner_auth_required');
      }

      if (u.startsWith('/api/timeline/memory')) return ok({ items: [{ id: 'tl-1', title: 'Good Timeline' }], summary: { memories_active: 1 } });
      if (u.startsWith('/api/agents/status')) return ok({ clients: [{ id: 'codex', name: 'Codex', connected: true }], connected_count: 1 });
      if (u.startsWith('/api/plugins')) return ok({ plugins: [{ id: 'pl-1', name: 'GitHub', enabled: true }], registries: [] });
      if (u.startsWith('/api/channels/chat/feeds')) return ok({ items: [{ id: 'feed-1', title: 'Feed Item' }], articles: [] });
      if (u.startsWith('/api/channels/status')) return ok({ channels: [{ source: 'browser', category: 'core', counts: { total: 42 } }], im_sessions: [] });
      if (u.startsWith('/api/vault/status')) return ok({
        initialized: true,
        unlocked: true,
        owner_session_valid: true,
        records: [{ id: 'rec-1', kind: 'person_profile', subject_id: 'self', label: 'Me', field_catalog: [] }],
        pending_requests: [{ id: 'req-keep', purpose: 'Phone' }],
        pending_requests_count: 1,
        extension_pairing: { pending: [{ pair_id: 'pair-keep' }] },
        api_key_proposals: [{ proposal_id: 'prop-keep', dedup_status: 'new' }],
      });
      if (u.startsWith('/api/vault/requests')) return ok({ requests: [{ id: 'req-keep', purpose: 'Phone' }] });
      if (u.startsWith('/api/vault/extension/pair/status')) return ok({ pending: [{ pair_id: 'pair-keep' }] });
      if (u.startsWith('/api/vault/api-key/proposals')) return ok({ proposals: [{ proposal_id: 'prop-keep', dedup_status: 'new' }] });
      if (u.startsWith('/api/vault/audit')) return ok({ audit: [{ id: 'aud-1', action: 'read' }] });
      if (u.startsWith('/api/vault/sync-receipts')) return ok({ created: 2, existing: 3 });
      if (u.startsWith('/api/command/search')) return ok({ items: [{ id: 'cmd-1', title: 'Found' }] });
      if (u.includes('/api/channels/chat/session/') && u.includes('/messages')) {
        return ok({ items: [{ id: 'msg-1', actor: 'self', text: 'hello' }] });
      }
      if (u.startsWith('/api/v2/md-memory/index')) return ok({ enabled: false });
      if (u.startsWith('/api/memory/atlas')) return ok({ memories: [], decisions: [], summary: {} });
      return ok({});
    };
  },
});

(async () => {
  const w = dom.window;
  await new Promise((r) => setTimeout(r, 180));
  const origToast = w.showToast;
  w.showToast = (msg, opts) => {
    toasts.push(String(msg || ''));
    if (origToast) origToast(msg, opts);
  };

  // 1. Direct fetchJsonChecked unit proofs
  const retryResult = await w.fetchJsonChecked('/api/test/retry-503-then-ok');
  const clampedDelay = w.eval('_parseRetryAfterMs({ headers: { get: () => "999" } }, 0, 3000)');

  const ac = new w.AbortController();
  const abortStart = Date.now();
  const abortPromise = w.fetchJsonChecked('/api/test/retry-abort', { signal: ac.signal });
  setTimeout(() => ac.abort(), 30);
  let abortErrName = '';
  try {
    await abortPromise;
  } catch (e) {
    abortErrName = e.name || '';
  }
  const abortElapsedMs = Date.now() - abortStart;

  let err403 = null;
  try {
    await w.fetchJsonChecked('/api/test/always-403');
  } catch (e) {
    err403 = { status: e.status, detail: e.detail };
  }

  // 2. Seed all last-good STATE.* slices cleanly
  await w.reloadAll(false);
  await w.loadVault();
  await w.loadVaultAudit();
  await w.fetchCmdK('hello');
  await w.previewChatSession('sess-1');

  const S = w.eval('STATE');
  const beforeSnap = {
    tlId: S.timeline?.items?.[0]?.id,
    agCnt: S.agents?.connected_count,
    plId: S.plugins?.plugins?.[0]?.id,
    wfId: S.connectorFeeds?.items?.[0]?.id,
    chCnt: S.channels?.channels?.[0]?.counts?.total,
    vaultUnlocked: S.vault?.unlocked,
    vaultPendingId: S.vault?.pending_requests?.[0]?.id,
    vaultPairId: S.vault?.extension_pairing?.pending?.[0]?.pair_id,
    cmdkId: S.cmdkItems?.[0]?.id,
    previewSid: S.previewSessionId,
    previewMsgId: S.previewMessages?.[0]?.id,
    auditLen: w.eval('_VAULT_AUDIT_ROWS ? _VAULT_AUDIT_ROWS.length : -1'),
  };

  // 3. Inject 503 database_busy across EVERY loader -> last-good STATE MUST survive intact!
  mode = 'fail503';
  await w.reloadAll(false);
  await w.loadTimeline();
  await w.loadVault();
  await w.loadAgents();
  await w.loadPlugins();
  await w.loadConnectorFeeds('wechat');
  await w.fetchCmdK('fail-query');
  await w.openPluginSession('sess-1');
  await w.previewChatSession('sess-2');
  await w.deleteChatSession('sess-1', 'Test Chat');
  await w.syncVaultReceipts();

  // Also test 403 on vault status + vault audit + _ensureVaultPoll preservation
  mode = 'fail403';
  S.tab = 'vault';
  w.eval('_stopVaultPoll()');
  await w.loadVault();
  // Reset _VAULT_AUDIT_ROWS to null so loadVaultAudit actually fetches and fails 403
  w.eval('_VAULT_AUDIT_ROWS = null');
  await w.loadVaultAudit();
  const auditAfter403 = w.eval('_VAULT_AUDIT_ROWS');

  // Verify _ensureVaultPoll with 403/503 does not wipe pending_requests
  let pollFn = null;
  const origSetInterval = w.setInterval;
  w.setInterval = (fn) => { pollFn = fn; return 9999; };
  w.eval('_stopVaultPoll(); _ensureVaultPoll();');
  w.setInterval = origSetInterval;
  if (pollFn) await pollFn();
  await new Promise((r) => setTimeout(r, 40));
  w.eval('_stopVaultPoll()');

  const afterSnap = {
    tlId: S.timeline?.items?.[0]?.id,
    agCnt: S.agents?.connected_count,
    plId: S.plugins?.plugins?.[0]?.id,
    wfId: S.connectorFeeds?.items?.[0]?.id,
    chCnt: S.channels?.channels?.[0]?.counts?.total,
    vaultUnlocked: S.vault?.unlocked,
    vaultPendingId: S.vault?.pending_requests?.[0]?.id,
    vaultPairId: S.vault?.extension_pairing?.pending?.[0]?.pair_id,
    cmdkId: S.cmdkItems?.[0]?.id,
    previewSid: S.previewSessionId,
    previewMsgId: S.previewMessages?.[0]?.id,
    auditAfter403,
  };

  console.log(JSON.stringify({
    errs: w.__errs,
    retryResult,
    retryProbeCalls,
    clampedDelay,
    abortErrName,
    abortElapsedMs,
    abortProbeCalls,
    err403,
    beforeSnap,
    afterSnap,
    hasFalseSyncToast: toasts.some((t) => t.includes('已同步脱敏索引')),
    hasSyncFailToast: toasts.some((t) => t.includes('同步脱敏索引失败')),
    hasDeleteFailToast: toasts.some((t) => t.includes('删除会话失败')),
  }));
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom(tmp_path, "wave3q_p1_1", script)
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"
    assert out["retryResult"] == {"recovered": True, "attempt": 3}
    assert out["retryProbeCalls"] == 3
    assert 0 <= out["clampedDelay"] <= 3000
    assert out["abortErrName"] == "AbortError"
    assert out["abortElapsedMs"] < 1200, "Abort during 503 Retry-After backoff must exit promptly"
    assert out["abortProbeCalls"] == 1
    assert out["err403"] == {"status": 403, "detail": "owner_auth_required"}

    assert out["beforeSnap"]["tlId"] == "tl-1"
    assert out["afterSnap"]["tlId"] == "tl-1"
    assert out["afterSnap"]["agCnt"] == 1
    assert out["afterSnap"]["plId"] == "pl-1"
    assert out["afterSnap"]["wfId"] == "feed-1"
    assert out["afterSnap"]["chCnt"] == 42
    assert out["afterSnap"]["vaultUnlocked"] is True
    assert out["afterSnap"]["vaultPendingId"] == "req-keep"
    assert out["afterSnap"]["vaultPairId"] == "pair-keep"
    assert out["afterSnap"]["cmdkId"] == "cmd-1"
    assert out["afterSnap"]["previewSid"] == "sess-1"
    assert out["afterSnap"]["previewMsgId"] == "msg-1"
    assert out["afterSnap"]["auditAfter403"] is None
    assert out["hasFalseSyncToast"] is False
    assert out["hasSyncFailToast"] is True
    assert out["hasDeleteFailToast"] is True


def test_wave3q_p1_2_os_auto_dark_matchmedia_sync_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

function runAutoDarkCase(useLegacyAddListener) {
  const listeners = [];
  const mq = {
    matches: false,
    ...(useLegacyAddListener
      ? {
          addListener(fn) { listeners.push(fn); },
          removeListener(fn) { const i = listeners.indexOf(fn); if (i >= 0) listeners.splice(i, 1); },
        }
      : {
          addEventListener(ev, fn) { if (ev === 'change') listeners.push(fn); },
          removeEventListener(ev, fn) { const i = listeners.indexOf(fn); if (i >= 0) listeners.splice(i, 1); },
        }),
  };
  const themeEvents = [];

  const dom = new JSDOM(payload.html, {
    url: 'http://127.0.0.1:8765/#warehouse',
    runScripts: 'dangerously',
    pretendToBeVisual: true,
    beforeParse(w) {
      w.__errs = [];
      w.addEventListener('error', (e) => w.__errs.push(String(e.message || e.error || 'err')));
      w.addEventListener('unhandledrejection', (e) => w.__errs.push(String(e.reason || 'rej')));
      w.addEventListener('rm:themechange', (e) => themeEvents.push(e.detail));
      w.matchMedia = () => mq;
      w.requestAnimationFrame = (fn) => setTimeout(() => fn(Date.now()), 0);
      w.cancelAnimationFrame = (id) => clearTimeout(id);
      w.navigator.clipboard = { writeText: async () => {} };
      w.fetch = async (url) => {
        const u = String(url);
        const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
        if (u.startsWith('/api/channels/warehouse-summary')) {
          return ok({
            ok: true,
            recommended_window: '7d',
            total_events: 500,
            effective_events: 450,
            total_chars: 120000,
            effective_rate: 0.9,
            sources: [{
              source: 'ai_chat',
              label: 'AI 对话',
              total: 500,
              effective: 450,
              effective_rate: 0.9,
              health_state: 'live',
              health_label: '实时',
              heartbeats: { '7d': [{ key: 'd1', label: '01', count: 50, level: 2 }] },
            }],
          });
        }
        if (u.startsWith('/api/channels/status')) return ok({ channels: [{ source: 'ai_chat', category: 'core', counts: { total: 500 } }], im_sessions: [] });
        if (u.startsWith('/api/agents/status')) return ok({ clients: [], connected_count: 0 });
        if (u.startsWith('/api/plugins')) return ok({ plugins: [], registries: [] });
        if (u.startsWith('/api/vault/status')) return ok({ initialized: false, unlocked: false });
        if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: {} });
        if (u.startsWith('/api/v2/md-memory/index')) return ok({ enabled: false });
        return ok({});
      };
    },
  });

  return (async () => {
    const w = dom.window;
    const doc = w.document;
    await new Promise((r) => setTimeout(r, 200));

    const whLightHtml = doc.getElementById('tab-warehouse')?.innerHTML || '';
    const btnLightHtml = doc.getElementById('themeBtn')?.innerHTML || '';
    const themeEventsBefore = themeEvents.length;

    // Simulate macOS OS Light -> Dark switch while STATE.theme === "system"
    mq.matches = true;
    listeners.forEach((fn) => fn({ matches: true }));
    await new Promise((r) => setTimeout(r, 30));

    const whDarkHtml = doc.getElementById('tab-warehouse')?.innerHTML || '';
    const btnDarkHtml = doc.getElementById('themeBtn')?.innerHTML || '';
    const lastEventAfterOsDark = themeEvents[themeEvents.length - 1] || null;
    const countAfterOsDark = themeEvents.length;

    // Explicit user override ("light"): OS switch back to light must NOT fire applyTheme
    w.eval('STATE.theme = "light"; applyTheme();');
    const countAfterExplicitLight = themeEvents.length;
    mq.matches = false;
    listeners.forEach((fn) => fn({ matches: false }));
    const countAfterIgnoredOsSwitch = themeEvents.length;

    return {
      errs: w.__errs,
      listenerCount: listeners.length,
      lightHasDarkBar: whLightHtml.includes('#1F2329'),
      lightBtnIsSun: btnLightHtml.includes('<circle'),
      darkHasBrightBar: whDarkHtml.includes('#E4E6EA'),
      darkHasStaleLightBar: whDarkHtml.includes('#1F2329'),
      darkHasDarkSeam: whDarkHtml.includes('#1E1F20'),
      darkBtnIsMoon: btnDarkHtml.includes('M21 12.79'),
      themeEventsBefore,
      countAfterOsDark,
      lastEventAfterOsDark,
      explicitOverrideIgnoredOs: countAfterExplicitLight === countAfterIgnoredOsSwitch,
    };
  })();
}

(async () => {
  const modern = await runAutoDarkCase(false);
  const legacy = await runAutoDarkCase(true);
  console.log(JSON.stringify({ modern, legacy }));
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom(tmp_path, "wave3q_p1_2", script)
    for label in ("modern", "legacy"):
        res = out[label]
        assert res["errs"] == [], f"{label} errs: {res['errs']}"
        assert res["listenerCount"] == 1
        assert res["lightHasDarkBar"] is True
        assert res["lightBtnIsSun"] is True
        assert res["darkHasBrightBar"] is True
        assert res["darkHasStaleLightBar"] is False
        assert res["darkHasDarkSeam"] is True
        assert res["darkBtnIsMoon"] is True
        assert res["countAfterOsDark"] > res["themeEventsBefore"]
        assert res["lastEventAfterOsDark"] == {"theme": "dark", "mode": "system"}
        assert res["explicitOverrideIgnoredOs"] is True


def test_wave3q_p1_3_stale_fetch_races_and_bounded_polls_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

let interceptRaces = false;
const pending = {
  timeline: [],
  knCard: [],
  knEv: [],
  knSearch: [],
  agents: [],
  plugins: [],
  feeds: [],
  preview: [],
};
let dreamPollCalls = 0;
let vaultPollCalls = 0;

function defer(list, meta) {
  return new Promise((resolve, reject) => {
    list.push({ resolve, reject, meta });
  });
}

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
    w.fetch = (url, opts) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });

      if (u.startsWith('/api/v1/dream/config') && interceptRaces) {
        dreamPollCalls += 1;
        return Promise.resolve(ok({ running_now: true, config: { enabled: true } }));
      }
      if (u.startsWith('/api/vault/requests') && interceptRaces) {
        vaultPollCalls += 1;
        return Promise.resolve(ok({ requests: [] }));
      }

      if (interceptRaces) {
        if (u.startsWith('/api/timeline/memory')) return defer(pending.timeline, u);
        if (u.startsWith('/api/v1/knowledge/cards/') && u.includes('/evidence/')) return defer(pending.knEv, u);
        if (u.startsWith('/api/v1/knowledge/cards/')) return defer(pending.knCard, u);
        if (u.startsWith('/api/v1/knowledge/search')) return defer(pending.knSearch, u);
        if (u.startsWith('/api/agents/status')) return defer(pending.agents, u);
        if (u.startsWith('/api/plugins')) return defer(pending.plugins, u);
        if (u.startsWith('/api/channels/chat/feeds')) return defer(pending.feeds, u);
        if (u.includes('/api/channels/chat/session/') && u.includes('/messages')) return defer(pending.preview, u);
      }

      if (u.startsWith('/api/v1/knowledge/vault/overview')) return Promise.resolve({ ok: false, status: 404, json: async () => ({}) });
      if (u.startsWith('/api/v1/knowledge/status')) return Promise.resolve(ok({ ok: true }));
      if (u.startsWith('/api/channels/status')) return Promise.resolve(ok({ channels: [], im_sessions: [] }));
      if (u.startsWith('/api/agents/status')) return Promise.resolve(ok({ clients: [], connected_count: 0 }));
      if (u.startsWith('/api/plugins')) return Promise.resolve(ok({ plugins: [], registries: [] }));
      if (u.startsWith('/api/vault/status')) return Promise.resolve(ok({ initialized: true, unlocked: true, pending_requests: [] }));
      if (u.startsWith('/api/timeline/memory')) return Promise.resolve(ok({ items: [], summary: {} }));
      if (u.startsWith('/api/v2/md-memory/index')) return Promise.resolve(ok({ enabled: false }));
      return Promise.resolve(ok({}));
    };
  },
});

(async () => {
  const w = dom.window;
  const doc = w.document;
  await new Promise((r) => setTimeout(r, 180));
  interceptRaces = true;
  const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
  const S = w.eval('STATE');
  const KN = w.eval('KN_STATE');

  // 1. Timeline stale race: slow "7d" must not overwrite fast "today"
  S.timelineRange = '7d';
  const tlSlow = w.loadTimeline();
  S.timelineRange = 'today';
  const tlFast = w.loadTimeline();
  pending.timeline[1].resolve(ok({ items: [{ id: 'tl-new' }], summary: {} }));
  await tlFast;
  pending.timeline[0].resolve(ok({ items: [{ id: 'tl-old' }], summary: {} }));
  await tlSlow;

  // 2. Knowledge card detail & evidence stale races
  const knSlow = w.loadKnowledgeCardDetail('card-A', { force: true });
  const knFast = w.loadKnowledgeCardDetail('card-B', { force: true });
  pending.knCard[1].resolve(ok({ card: { id: 'card-B', user_note: 'Note B', synced_to_ai: true } }));
  await knFast;
  pending.knCard[0].resolve(ok({ card: { id: 'card-A', user_note: 'Note A', synced_to_ai: false } }));
  await knSlow;

  const evSlow = w.loadKnowledgeEvidence('card-B', 'item-1');
  const evFast = w.loadKnowledgeEvidence('card-B', 'item-2');
  pending.knEv[1].resolve(ok({ evidence: 'EV-2' }));
  await evFast;
  pending.knEv[0].resolve(ok({ evidence: 'EV-1' }));
  await evSlow;

  // 3. Agents / Plugins / ConnectorFeeds stale races
  const agSlow = w.loadAgents(false);
  const agFast = w.loadAgents(true);
  pending.agents[1].resolve(ok({ clients: [{ id: 'new-agent' }], connected_count: 2 }));
  await agFast;
  pending.agents[0].resolve(ok({ clients: [{ id: 'old-agent' }], connected_count: 1 }));
  await agSlow;

  const plSlow = w.loadPlugins();
  const plFast = w.loadPlugins();
  pending.plugins[1].resolve(ok({ plugins: [{ id: 'new-pl' }], registries: [] }));
  await plFast;
  pending.plugins[0].resolve(ok({ plugins: [{ id: 'old-pl' }], registries: [] }));
  await plSlow;

  const fdSlow = w.loadConnectorFeeds('src-a');
  const fdFast = w.loadConnectorFeeds('src-b');
  pending.feeds[1].resolve(ok({ items: [{ id: 'feed-new' }] }));
  await fdFast;
  pending.feeds[0].resolve(ok({ items: [{ id: 'feed-old' }] }));
  await fdSlow;

  // 4. previewChatSession stale race
  S.previewSessionId = null;
  const pvSlow = w.previewChatSession('sess-A');
  const pvFast = w.previewChatSession('sess-B');
  pending.preview[1].resolve(ok({ items: [{ id: 'msg-B' }] }));
  await pvFast;
  pending.preview[0].resolve(ok({ items: [{ id: 'msg-A' }] }));
  await pvSlow;

  // 5. Dream poll: hidden pause + bounded maxTicks cutoff
  let hiddenVal = true;
  Object.defineProperty(doc, 'hidden', { configurable: true, get: () => hiddenVal });
  dreamPollCalls = 0;
  w.eval('_stopDreamPoll(); DREAM_CTRL_STATE.triggering = true; _startDreamPoll({ intervalMs: 12, maxTicks: 3, maxMs: 5000 });');
  await new Promise((r) => setTimeout(r, 60));
  const dreamCallsWhileHidden = dreamPollCalls;

  // Now unhide and let bounded cutoff stop at maxTicks=3 even while running_now stays true
  hiddenVal = false;
  await new Promise((r) => setTimeout(r, 120));
  const dreamCallsAfterVisible = dreamPollCalls;
  const dreamTimerAfterCutoff = w.eval('DREAM_CTRL_STATE.pollTimer');
  const dreamTriggeringAfterCutoff = w.eval('DREAM_CTRL_STATE.triggering');
  await new Promise((r) => setTimeout(r, 60));
  const dreamCallsAfterExtraWait = dreamPollCalls;

  // 6. Vault poll: skips when document.hidden === true
  hiddenVal = true;
  S.tab = 'vault';
  vaultPollCalls = 0;
  let capturedVaultTick = null;
  const origSetInterval = w.setInterval;
  w.setInterval = (fn) => { capturedVaultTick = fn; return 8888; };
  w.eval('_stopVaultPoll(); _ensureVaultPoll();');
  w.setInterval = origSetInterval;
  if (capturedVaultTick) await capturedVaultTick();
  const vaultCallsWhileHidden = vaultPollCalls;
  hiddenVal = false;
  if (capturedVaultTick) await capturedVaultTick();
  const vaultCallsWhenVisible = vaultPollCalls;
  w.eval('_stopVaultPoll()');

  console.log(JSON.stringify({
    errs: w.__errs,
    tlId: S.timeline?.items?.[0]?.id,
    knCardId: KN.selectedCardId,
    knNote: KN.noteDraft,
    knItemId: KN.selectedItemId,
    knHasStaleEv1Cached: Boolean(KN.evidenceCache['card-B:item-1']),
    knHasFreshEv2Cached: Boolean(KN.evidenceCache['card-B:item-2']),
    agId: S.agents?.clients?.[0]?.id,
    plId: S.plugins?.plugins?.[0]?.id,
    fdId: S.connectorFeeds?.items?.[0]?.id,
    pvSid: S.previewSessionId,
    pvMsgId: S.previewMessages?.[0]?.id,
    dreamCallsWhileHidden,
    dreamCallsAfterVisible,
    dreamCallsAfterExtraWait,
    dreamTimerAfterCutoff,
    dreamTriggeringAfterCutoff,
    vaultCallsWhileHidden,
    vaultCallsWhenVisible,
  }));
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom(tmp_path, "wave3q_p1_3", script)
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"
    assert out["tlId"] == "tl-new"
    assert out["knCardId"] == "card-B"
    assert out["knNote"] == "Note B"
    assert out["knItemId"] == "item-2"
    assert out["knHasFreshEv2Cached"] is True
    assert out["knHasStaleEv1Cached"] is False
    assert out["agId"] == "new-agent"
    assert out["plId"] == "new-pl"
    assert out["fdId"] == "feed-new"
    assert out["pvSid"] == "sess-B"
    assert out["pvMsgId"] == "msg-B"

    assert out["dreamCallsWhileHidden"] == 0
    assert out["dreamCallsAfterVisible"] == 3
    assert out["dreamCallsAfterExtraWait"] == 3
    assert out["dreamTimerAfterCutoff"] is None
    assert out["dreamTriggeringAfterCutoff"] is False

    assert out["vaultCallsWhileHidden"] == 0
    assert out["vaultCallsWhenVisible"] == 1


def test_wave3q_p2_1_pdf_preview_mime_guard_and_safe_release_url_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

let blobMode = 'html';
let createdObjectUrls = 0;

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
    w.URL.createObjectURL = () => {
      createdObjectUrls += 1;
      return `blob:http://127.0.0.1:8765/mock-${createdObjectUrls}`;
    };
    w.URL.revokeObjectURL = () => {};
    w.fetch = async (url) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/vault/attachment/')) {
        if (blobMode === 'html') {
          return {
            ok: true,
            status: 200,
            headers: { get: () => 'text/html' },
            blob: async () => new Blob(['<script>alert(1)</script>'], { type: 'text/html' }),
          };
        }
        if (blobMode === 'svg') {
          return {
            ok: true,
            status: 200,
            headers: { get: () => 'image/svg+xml' },
            blob: async () => new Blob(['<svg onload="alert(1)"></svg>'], { type: 'image/svg+xml' }),
          };
        }
        if (blobMode === 'spoofed_pdf') {
          return {
            ok: true,
            status: 200,
            headers: { get: () => 'application/pdf' },
            blob: async () => new Blob(['<html><script>alert(1)</script></html>'], { type: 'application/pdf' }),
          };
        }
        return {
          ok: true,
          status: 200,
          headers: { get: () => 'application/pdf' },
          blob: async () => new Blob(['%PDF-1.7\n1 0 obj\n<<>>\nendobj\n'], { type: 'application/pdf' }),
        };
      }
      if (u.startsWith('/api/vault/status')) return ok({ initialized: true, unlocked: true, owner_session_valid: true, records: [], pending_requests: [] });
      if (u.startsWith('/api/channels/status')) return ok({ channels: [], im_sessions: [] });
      if (u.startsWith('/api/agents/status')) return ok({ clients: [], connected_count: 0 });
      if (u.startsWith('/api/plugins')) return ok({ plugins: [], registries: [] });
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: {} });
      if (u.startsWith('/api/v2/md-memory/index')) return ok({ enabled: false });
      return ok({});
    };
  },
});

(async () => {
  const w = dom.window;
  const doc = w.document;
  await new Promise((r) => setTimeout(r, 180));
  w.eval('STATE.vault = { initialized: true, unlocked: true, owner_session_valid: true, records: [], pending_requests: [] };');

  async function probePreview(m) {
    blobMode = m;
    const beforeUrls = createdObjectUrls;
    w.openPreviewModal('/api/vault/attachment/att-1', 'doc.pdf', 'application/pdf', '/api/vault/attachment/att-1?download=1', {});
    await new Promise((r) => setTimeout(r, 40));
    const frame = doc.getElementById('previewModalFrame');
    const res = {
      hasFrame: Boolean(frame),
      frameSrc: frame ? frame.getAttribute('src') : '',
      frameReferrer: frame ? frame.getAttribute('referrerpolicy') : '',
      frameHasSandbox: frame ? frame.hasAttribute('sandbox') : false,
      bodyText: doc.getElementById('previewBody')?.textContent || '',
      createdBlobUrls: createdObjectUrls - beforeUrls,
    };
    w.closePreviewModal();
    return res;
  }

  const htmlCase = await probePreview('html');
  const svgCase = await probePreview('svg');
  const spoofCase = await probePreview('spoofed_pdf');
  const validPdfCase = await probePreview('valid_pdf');

  // Update modal release_url hygiene
  w.eval('STATE.appUpdate = { current_version: "0.4.9", latest_version: "0.5.0", update_available: true, release_url: "javascript:alert(1)" }; renderUpdateModal();');
  const jsLink = doc.querySelector('#updateModalBody .upd-link');
  const badUrlResult = { href: jsLink?.getAttribute('href'), rel: jsLink?.getAttribute('rel') };

  w.eval('STATE.appUpdate = { current_version: "0.4.9", latest_version: "0.5.0", update_available: true, release_url: "https://github.com/rawmemory/raw-memory/releases/tag/v0.5.0" }; renderUpdateModal();');
  const okLink = doc.querySelector('#updateModalBody .upd-link');
  const goodUrlResult = { href: okLink?.getAttribute('href'), rel: okLink?.getAttribute('rel') };

  w.eval('_stopVaultPoll()');
  console.log(JSON.stringify({
    errs: w.__errs,
    htmlCase,
    svgCase,
    spoofCase,
    validPdfCase,
    badUrlResult,
    goodUrlResult,
  }));
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom(tmp_path, "wave3q_p2_1", script)
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"

    for bad in ("htmlCase", "svgCase", "spoofCase"):
        assert out[bad]["hasFrame"] is False, f"{bad} must NOT mount previewModalFrame"
        assert out[bad]["createdBlobUrls"] == 0, f"{bad} must NOT allocate a blob URL"
        assert "禁止内嵌预览" in out[bad]["bodyText"]

    pdf = out["validPdfCase"]
    assert pdf["hasFrame"] is True
    assert pdf["frameSrc"].startswith("blob:")
    assert pdf["frameReferrer"] == "no-referrer"
    assert pdf["frameHasSandbox"] is False, "PDF iframe must not use sandbox (breaks Chrome/Safari PDF viewer)"
    assert pdf["createdBlobUrls"] == 1

    assert out["badUrlResult"]["href"] == "https://rawmemory.app/zh/beta"
    assert out["badUrlResult"]["rel"] == "noopener noreferrer"
    assert out["goodUrlResult"]["href"] == "https://github.com/rawmemory/raw-memory/releases/tag/v0.5.0"
    assert out["goodUrlResult"]["rel"] == "noopener noreferrer"


def test_wave3q_p2_2_and_p2_3_today_copy_parity_and_mobile_tab_scroll_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

let scrollCalls = [];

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
    Object.defineProperty(w, 'innerWidth', { value: 390, writable: true, configurable: true });
    w.Element.prototype.scrollIntoView = function (opts) {
      scrollCalls.push({
        tab: this.dataset ? this.dataset.tab : '',
        cls: this.className || '',
        opts,
      });
    };
    w.fetch = async (url) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/v1/today/pulse')) {
        return ok({
          recall: { total_recalls: 2011, active_memories: 80 },
          rhythm: { streak_days: 5, days: [] },
          recent_recalls: [],
        });
      }
      if (u.startsWith('/api/v1/connect/overview')) {
        return ok({
          ok: true,
          sources: { active_count: 12, items: [{ id: 'browser', label: '浏览器', active: true, count: 100 }] },
          local: { connected_count: 2, connected_names: ['Antigravity', 'Codex'], paused: false, clients: [] },
          remote: { running: false, active_grants_count: 0 },
        });
      }
      if (u.startsWith('/api/channels/status')) {
        return ok({
          channels: [
            { source: 'browser', category: 'core', counts: { total: 100 } },
            { source: 'window', category: 'core', counts: { total: 50 } },
            { source: 'dev.github', category: 'plugin', counts: { total: 20 }, last_run: { ok: true, status: 'degraded', notes: ['partial error'] } },
          ],
          doctors: {
            window: { accessibility_trusted: false, accessibility_needs_permission: true },
          },
          im_sessions: [],
        });
      }
      if (u.startsWith('/api/agents/status')) return ok({ clients: [{ id: 'codex', name: 'Codex', connected: true }], connected_count: 2 });
      if (u.startsWith('/api/plugins')) return ok({ plugins: [], registries: [] });
      if (u.startsWith('/api/vault/status')) return ok({ initialized: false, unlocked: false, pending_requests: [] });
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: {} });
      if (u.startsWith('/api/v2/md-memory/index')) return ok({ enabled: false });
      return ok({});
    };
  },
});

(async () => {
  const w = dom.window;
  const doc = w.document;
  await new Promise((r) => setTimeout(r, 220));

  const readRail = () => ({
    tagText: doc.querySelector('#hb-rail-host .hb-status-tag')?.textContent?.trim() || '',
    tagCls: doc.querySelector('#hb-rail-host .hb-status-tag')?.className || '',
    railText: doc.getElementById('hb-rail-host')?.textContent || '',
    emptyRecallsText: doc.querySelector('#hb-rail-host .hb-rail-empty')?.textContent?.trim() || '',
  });

  // 1. Degraded GitHub + missing accessibility on window + connected agents with empty recent_recalls
  const degradedConnected = readRail();

  // 2. Only missing permission (no failing source) -> MUST NOT show 正常运转
  w.eval(`
    STATE.channels.channels[2].last_run = { ok: true, status: "ok" };
    renderTodayRailSlot();
  `);
  const permOnly = readRail();

  // 3. Unconnected agents -> keeps unconnected copy
  w.eval(`
    CONNECT_HUB_STATE.overview.local.connected_count = 0;
    CONNECT_HUB_STATE.overview.local.connected_names = [];
    STATE.agents = { clients: [], connected_count: 0 };
    renderTodayRailSlot();
  `);
  const unconnected = readRail();

  // 4. Mobile 390px tab switch scrolls active nav pill into view
  scrollCalls = [];
  w.switchTab('warehouse');
  w.switchTab('vault');
  const mobileScrollCalls = [...scrollCalls];

  // 5. Desktop 1440px (no overflow) does not needlessly scrollIntoView
  scrollCalls = [];
  w.innerWidth = 1440;
  w.switchTab('agents');
  const desktopScrollCalls = [...scrollCalls];

  // 6. Missing scrollIntoView (vanilla JSDOM) throws zero errors
  w.innerWidth = 390;
  delete w.Element.prototype.scrollIntoView;
  w.switchTab('warehouse');
  w.switchTab('vault');

  w.eval('_stopVaultPoll()');
  console.log(JSON.stringify({
    errs: w.__errs,
    degradedConnected,
    permOnly,
    unconnected,
    mobileScrollCalls,
    desktopScrollCalls,
  }));
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom(tmp_path, "wave3q_p2_2_3", script)
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"

    dc = out["degradedConnected"]
    assert "正常运转" not in dc["tagText"]
    assert "is-error" in dc["tagCls"]
    assert "12 个数据源采集正常" not in dc["railText"]
    assert "1 个数据源同步异常" in dc["railText"]
    assert "1 个数据源缺少系统权限" in dc["railText"]
    assert "其余 10 个数据源正常" in dc["railText"]
    assert "接入 AI 助手后" not in dc["emptyRecallsText"]
    assert "已连接 AI 助手" in dc["emptyRecallsText"]

    po = out["permOnly"]
    assert "正常运转" not in po["tagText"]
    assert "is-warn" in po["tagCls"]
    assert "1 个源缺少权限" in po["tagText"]
    assert "1 个数据源缺少系统权限" in po["railText"]
    assert "其余 11 个数据源正常" in po["railText"]

    uc = out["unconnected"]
    assert uc["emptyRecallsText"] == "接入 AI 助手后，每次自动召回会记录在这里。"

    m_calls = out["mobileScrollCalls"]
    assert [c["tab"] for c in m_calls] == ["warehouse", "vault"]
    for c in m_calls:
        assert c["opts"] == {"inline": "center", "block": "nearest"}
    assert out["desktopScrollCalls"] == []
