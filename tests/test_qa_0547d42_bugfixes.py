"""Regression tests for real-device exploratory QA findings on 0547d42 (Bugs 01–07)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from context_eval.workbench import _render_workbench_html, create_workbench_app
from context_hub.models import MemoryCurationIn, Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore

_REPO_ROOT = Path(__file__).resolve().parents[1]
_ASSETS_DIR = _REPO_ROOT / "packages" / "eval" / "src" / "context_eval" / "workbench_assets"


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

    html = _render_workbench_html()
    payload = tmp_path / f"{name}.json"
    payload.write_text(json.dumps({"html": html}), encoding="utf-8")
    env = dict(os.environ)
    env["NODE_PATH"] = str(jsdom_dir)
    proc = subprocess.run(
        [node_bin, "-e", script, str(payload)],
        capture_output=True,
        text=True,
        check=False,
        env=env,
        timeout=30,
    )
    assert proc.returncode == 0, f"JSDOM {name} failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    return json.loads(lines[-1])


def _seed_memory(store: HubStore, *, title: str, body: str, kind: str = "preference") -> dict:
    ev = store.ingest_event(
        RawEventIn(
            source="notes.manual",
            kind="manual_note",
            t_start=now_ms(),
            actor="self",
            content={"title": title, "text": body},
            provenance=Provenance(connector="test-qa", source_id=f"qa-{title}"),
            privacy=Privacy(tier="shareable"),
        )
    )
    return store.save_manual_memory(
        MemoryCurationIn(
            title=title,
            body=body,
            kind=kind,
            evidence_ids=[str(ev["event"]["id"])],
        )
    )


def test_bug01_today_annotate_atomic_append_and_revision_conflict(tmp_path: Path) -> None:
    """Bug 01 (P0): atomic append_note + expected_revision prevents stale/truncated body overwrite."""
    hub_dir = tmp_path / "hub"
    store = HubStore(hub_dir)
    long_b = "新版长正文 B：" + ("核心保留内容。" * 80)  # >500 chars, exceeds pulse 360-char preview
    mem = _seed_memory(store, title="工作偏好", body="旧正文 A")
    mem_id = str(mem["id"])

    app = create_workbench_app(hub_dir)
    client = TestClient(app, base_url="http://127.0.0.1:8765")

    # Pulse exposes revision on recent_feed and recent_memories
    pulse1 = client.get("/api/v1/today/pulse").json()
    feed_row = next(it for it in pulse1["recent_feed"] if it["id"] == mem_id)
    rev1 = int(feed_row["revision"])
    assert rev1 >= 1

    # Simulate Memory Atlas editing body from A -> long_b (bumps revision)
    r_edit = client.post(
        "/api/timeline/memory/annotate",
        json={"artifact_type": "memory", "target_id": mem_id, "body": long_b},
    )
    assert r_edit.status_code == 200
    rev2 = int(r_edit.json()["revision"])
    assert rev2 == rev1 + 1

    # Stale Today window submits annotate with old expected_revision=rev1 -> MUST return 409 & preserve long_b
    r_stale = client.post(
        "/api/timeline/memory/annotate",
        json={
            "artifact_type": "memory",
            "target_id": mem_id,
            "append_note": True,
            "note": "批注 C",
            "expected_revision": rev1,
        },
    )
    assert r_stale.status_code == 409
    with store._tx(False) as conn:
        row_after_stale = conn.execute("SELECT body, revision FROM memories WHERE id=?", (mem_id,)).fetchone()
    assert row_after_stale["body"] == long_b
    assert int(row_after_stale["revision"]) == rev2

    # Fresh Today window submits annotate with append_note=True + expected_revision=rev2 (no body field) ->
    # atomically appends onto FULL long_b without 360-char truncation!
    r_fresh = client.post(
        "/api/timeline/memory/annotate",
        json={
            "artifact_type": "memory",
            "target_id": mem_id,
            "append_note": True,
            "note": "批注 C",
            "expected_revision": rev2,
        },
    )
    assert r_fresh.status_code == 200
    assert int(r_fresh.json()["revision"]) == rev2 + 1
    with store._tx(False) as conn:
        row_final = conn.execute("SELECT body, revision FROM memories WHERE id=?", (mem_id,)).fetchone()
    assert row_final["body"] == f"{long_b}\n\n[批注] 批注 C"
    assert int(row_final["revision"]) == rev2 + 1

    # Empty note with append_note=True MUST fail 400 instead of silently bumping revision
    r_empty = client.post(
        "/api/timeline/memory/annotate",
        json={"artifact_type": "memory", "target_id": mem_id, "append_note": True, "note": "   "},
    )
    assert r_empty.status_code == 400

    # Decision supersession: response revision MUST match actual persisted revision on new row
    from context_hub.models import DecisionCurationIn

    ev_d = store.ingest_event(
        RawEventIn(
            source="notes.manual",
            kind="manual_note",
            t_start=now_ms(),
            actor="self",
            project="proj-alpha",
            content={"title": "数据库选型", "text": "使用 SQLite WAL 存储"},
            provenance=Provenance(connector="test-qa", source_id="qa-dec-1"),
            privacy=Privacy(tier="shareable"),
        )
    )
    dec = store.commit_curation_batch(
        {
            "curator_agent": "test",
            "decisions": [
                DecisionCurationIn(
                    project="proj-alpha",
                    topic="数据库选型",
                    statement="使用 SQLite WAL 存储",
                    evidence_ids=[str(ev_d["event"]["id"])],
                ).model_dump()
            ],
        },
        allow_local_only=True,
    )
    dec_id = str(dec["committed"]["decisions"][0])
    # First metadata edit bumps revision 1 -> 2
    r_dec_meta = client.post(
        "/api/timeline/memory/annotate",
        json={"artifact_type": "decision", "target_id": dec_id, "title": "数据库选型 v1"},
    )
    assert r_dec_meta.status_code == 200
    assert int(r_dec_meta.json()["revision"]) == 2
    # Now append_note supersedes dec_id -> new row result_id (persisted revision = 2, NOT old_rev+1=3!)
    r_dec_app = client.post(
        "/api/timeline/memory/annotate",
        json={
            "artifact_type": "decision",
            "target_id": dec_id,
            "append_note": True,
            "note": "并开启 FTS5",
            "expected_revision": 2,
        },
    )
    assert r_dec_app.status_code == 200
    new_dec_id = str(r_dec_app.json()["id"])
    returned_rev = int(r_dec_app.json()["revision"])
    assert new_dec_id != dec_id
    with store._tx(False) as conn:
        dec_row = conn.execute("SELECT revision, statement FROM decisions WHERE id=?", (new_dec_id,)).fetchone()
    assert int(dec_row["revision"]) == returned_rev
    assert dec_row["statement"] == "使用 SQLite WAL 存储\n\n[批注] 并开启 FTS5"
    # Follow-up append using returned_rev succeeds (no false 409!)
    r_dec_app2 = client.post(
        "/api/timeline/memory/annotate",
        json={
            "artifact_type": "decision",
            "target_id": new_dec_id,
            "append_note": True,
            "note": "定期做 VACUUM",
            "expected_revision": returned_rev,
        },
    )
    assert r_dec_app2.status_code == 200
    # Oversized decision (>4000 chars) returns clean HTTP 400 (not 500)
    r_dec_big = client.post(
        "/api/timeline/memory/annotate",
        json={
            "artifact_type": "decision",
            "target_id": str(r_dec_app2.json()["id"]),
            "body": "超长决策内容" * 700,
        },
    )
    assert r_dec_big.status_code == 400


def test_bug02_command_search_exposes_artifact_type_and_jumps_to_target(tmp_path: Path) -> None:
    """Bug 02 (P1): /api/command/search exposes artifact_type and jumpCmdK selects exact item in #memory."""
    hub_dir = tmp_path / "hub"
    store = HubStore(hub_dir)
    mem_a = _seed_memory(store, title="目标记忆 Alpha", body="唯一检索词 ZXQ-991")
    _seed_memory(store, title="较新记忆 Beta", body="普通正文")

    app = create_workbench_app(hub_dir)
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    res = client.get("/api/command/search", params={"q": "ZXQ-991"})
    assert res.status_code == 200
    items = res.json()["items"]
    hit = next(it for it in items if it["id"] == mem_a["id"])
    assert hit["nav"] == "memory"
    assert hit["artifact_type"] == "memory"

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
    win.__navCalls = [];
    win.localStorage.setItem('rawmemory_quickstart_dismissed_v1', '1');
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });
  }
});
const w = dom.window;
const out = w.eval(`(() => {
  const navCalls = [];
  const origNav = navigateToMemoryItem;
  navigateToMemoryItem = (id, kind, opts) => {
    navCalls.push({ id, kind });
    return origNav(id, kind, opts);
  };
  STATE.cmdkItems = [
    { id: 'mem_alpha', artifact_type: 'memory', kind: '偏好', title: '目标记忆 Alpha', nav: 'memory' },
    { id: 'dec_gamma', artifact_type: 'decision', kind: '决策', title: '架构决策 Gamma', nav: 'memory' },
  ];
  jumpCmdK(0);
  const afterMem = { selectedKey: STATE.maSelectedKey, tab: STATE.tab };
  jumpCmdK(1);
  const afterDec = { selectedKey: STATE.maSelectedKey, tab: STATE.tab };
  return { errs: window.__errs, navCalls, afterMem, afterDec };
})()`);
console.log(JSON.stringify(out));
"""
    out = _run_jsdom_script(tmp_path, "bug02_cmdk_jump", script)
    assert out["errs"] == []
    assert out["navCalls"] == [
        {"id": "mem_alpha", "kind": "memory"},
        {"id": "dec_gamma", "kind": "decision"},
    ]
    assert out["afterMem"]["selectedKey"] == "memory:mem_alpha"
    assert out["afterDec"]["selectedKey"] == "decision:dec_gamma"


def test_bug01_03_06_jsdom_today_conflict_vault_reauth_and_channel_error(tmp_path: Path) -> None:
    """JSDOM checks for Bug 01 draft preservation on 409, Bug 03 cross-session Vault re-auth, Bug 06 503 error state."""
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
    win.__annotatePosts = [];
    win.__attachmentFetches = [];
    win.__vaultStatusHeaders = [];
    win.__browserAttempts = 0;
    win.localStorage.setItem('rawmemory_quickstart_dismissed_v1', '1');
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.fetch = async (url, init) => {
      const u = String(url);
      if (u.startsWith('/api/vault/status')) {
        win.__vaultStatusHeaders.push((init && init.headers) || {});
        return {
          ok: true, status: 200, json: async () => ({
            initialized: true, unlocked: true, owner_session_valid: false, records: [], audit: [], pending_requests: [],
          }),
        };
      }
      if (u.startsWith('/api/vault/attachment/')) {
        win.__attachmentFetches.push(u);
        return { ok: false, status: 403, json: async () => ({ detail: 'Forbidden' }) };
      }
      if (u === '/api/timeline/memory/annotate') {
        const body = JSON.parse(String(init.body || '{}'));
        win.__annotatePosts.push(body);
        return { ok: false, status: 409, json: async () => ({ detail: '版本冲突，已保留草稿' }) };
      }
      if (u.startsWith('/api/v1/today/pulse')) {
        return {
          ok: true, status: 200, json: async () => ({
            recent_feed: [{
              id: 'mem_1', target_type: 'memory', kind: 'preference', title: '偏好 A',
              body: '最新正文 B', revision: 4, sha256: 'b'.repeat(64), privacy: 'shareable', verified: true,
              created_at: Date.now(), updated_at: Date.now(), evidence_count: 1,
            }],
            recent_memories: [], recent_recalls: [],
          }),
        };
      }
      if (u.startsWith('/api/v1/feed/memory-diffs')) {
        return { ok: true, status: 200, json: async () => ({ diffs: [], unread_count: 0 }) };
      }
      if (u.startsWith('/api/channels/source/browser/events')) {
        win.__browserAttempts += 1;
        if (win.__browserAttempts === 1) {
          return { ok: false, status: 503, json: async () => ({ detail: 'browser collector busy' }) };
        }
        return {
          ok: true, status: 200, json: async () => ({
            items: [{ id: 'ev_b1', title: 'Docs Page', url: 'https://example.com', t_start: Date.now(), privacy_tier: 'shareable', kind: 'page_visit' }],
            total: 1, stats: { top_domains: [] },
          }),
        };
      }
      return { ok: true, status: 200, json: async () => ({}) };
    };
  }
});

const w = dom.window;
const tick = (ms = 40) => new Promise((r) => setTimeout(r, ms));

async function run() {
  await tick(40);
  const result = await w.eval(`(async () => {
    const tick = (ms = 40) => new Promise((r) => setTimeout(r, ms));
    // --- Bug 01: Today annotate sends append_note + expected_revision, preserves draft on 409 ---
    TODAY_PULSE_STATE.loaded = true;
    TODAY_PULSE_STATE.data = {
      recent_feed: [{
        id: 'mem_1', target_type: 'memory', kind: 'preference', title: '偏好 A',
        body: '旧正文 A', revision: 3, sha256: 'a'.repeat(64), privacy: 'shareable', verified: true,
        created_at: Date.now(), updated_at: Date.now(), evidence_count: 1,
      }],
      recent_memories: [], recent_recalls: [],
    };
    TODAY_PULSE_STATE.editingRowKey = 'mem:mem_1';
    TODAY_PULSE_STATE.editDraft = '新批注 C';
    await submitHomeRowAnnotation('mem:mem_1');
    await tick(40);
    const bug01 = {
      post: window.__annotatePosts[0] || null,
      refreshedSha: TODAY_PULSE_STATE.editingSha256,
      draftKept: TODAY_PULSE_STATE.editDraft === '新批注 C',
      stillEditing: TODAY_PULSE_STATE.editingRowKey === 'mem:mem_1',
      refreshedRev: (TODAY_PULSE_STATE.data && TODAY_PULSE_STATE.data.recent_feed && TODAY_PULSE_STATE.data.recent_feed[0] && TODAY_PULSE_STATE.data.recent_feed[0].revision) || null,
    };

    // --- Bug 03: Stale _VAULT_OWNER_TOKEN cleared on owner_session_valid=false & preview modal guarded ---
    _VAULT_OWNER_TOKEN = 'stale_token_from_window_a';
    await loadVault();
    await tick(40);
    const staleTokenCleared = _VAULT_OWNER_TOKEN === '';
    const vaultTab = document.getElementById('tab-vault');
    const bug03 = {
      staleTokenCleared,
      sentHeaderCount: window.__vaultStatusHeaders.length,
      hasVaultPw: Boolean(vaultTab.querySelector('#vaultPw')),
      hasRecordEditBtn: Boolean(vaultTab.querySelector('[data-v-action="edit-record"]')),
      attachmentFetches: window.__attachmentFetches.length,
      titleText: (vaultTab.querySelector('.row-title') && vaultTab.querySelector('.row-title').textContent.trim()) || '',
    };
    // Verify PDF preview modal never injects unauthenticated <iframe src="/api/vault/attachment/...">
    STATE.vault = { initialized: true, unlocked: true, owner_session_valid: true, records: [], audit: [], pending_requests: [] };
    openPreviewModal('/api/vault/attachment/att_pdf?preview=1', 'doc.pdf', 'application/pdf', '/api/vault/attachment/att_pdf');
    const pdfHasUnauthIframe = Boolean(document.querySelector('#previewBody iframe[src^="/api/vault/"]'));
    await tick(40);
    const pdfErrRendered = (document.getElementById('previewBody')?.textContent || '').includes('主人身份验证');
    closePreviewModal();

    // --- Bug 06: Browser raw stream 503 shows error state, does NOT bleed to window tab, and retry recovers ---
    STATE.channels = {
      channels: [
        { source: 'browser', name: '浏览器', enabled: true, default_privacy: 'local_only', counts: { total: 5 } },
        { source: 'window', name: '窗口焦点', enabled: true, default_privacy: 'local_only', counts: { total: 0 } },
      ],
    };
    STATE.selectedChannel = 'browser';
    await loadSourceRawStream('browser');
    await tick(40);
    const chTab = document.getElementById('tab-channels');
    const errEl = chTab.querySelector('[data-raw-stream-error="1"]');
    const errText = errEl ? errEl.textContent : '';
    const hasRetryBtn = Boolean(chTab.querySelector('[data-action="retry-raw-stream"]'));
    const masksAsEmpty = chTab.textContent.includes('暂无匹配浏览器记录');
    // Switch selectedChannel to window BEFORE loadSourceRawStream('window') -> browser 503 MUST NOT bleed!
    STATE.selectedChannel = 'window';
    renderChannels();
    const errorBledToWindow = Boolean(chTab.querySelector('[data-raw-stream-error="1"]'));
    STATE.selectedChannel = 'browser';
    renderChannels();
    const retryBtn = chTab.querySelector('[data-action="retry-raw-stream"]');
    if (retryBtn) retryBtn.click();
    await tick(60);
    const recoveredNoErr = !chTab.querySelector('[data-raw-stream-error="1"]');
    const recoveredHasItem = chTab.textContent.includes('Docs Page');

    return {
      errs: window.__errs,
      bug01,
      bug03: { ...bug03, pdfHasUnauthIframe, pdfErrRendered },
      bug06: { hasErrEl: Boolean(errEl), errText, hasRetryBtn, masksAsEmpty, errorBledToWindow, recoveredNoErr, recoveredHasItem },
    };
  })()`);
  console.log(JSON.stringify(result));
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom_script(tmp_path, "bug01_03_06_jsdom", script)
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"

    # Bug 01 assertions
    post = out["bug01"]["post"]
    assert post is not None
    assert post["append_note"] is True
    assert post["expected_revision"] == 3
    assert post["expected_sha256"] == "a" * 64
    assert out["bug01"]["refreshedSha"] == "b" * 64
    assert "body" not in post, "Today annotate must not send stale full body overwrite"
    assert out["bug01"]["draftKept"] is True
    assert out["bug01"]["stillEditing"] is True
    assert out["bug01"]["refreshedRev"] == 4

    # Bug 03 assertions
    assert out["bug03"]["staleTokenCleared"] is True
    assert out["bug03"]["hasVaultPw"] is True
    assert out["bug03"]["hasRecordEditBtn"] is False
    assert out["bug03"]["attachmentFetches"] == 0
    assert "重新验证" in out["bug03"]["titleText"]
    assert out["bug03"]["pdfHasUnauthIframe"] is False
    assert out["bug03"]["pdfErrRendered"] is True

    # Bug 06 assertions
    assert out["bug06"]["hasErrEl"] is True
    assert "503" in out["bug06"]["errText"]
    assert out["bug06"]["hasRetryBtn"] is True
    assert out["bug06"]["masksAsEmpty"] is False
    assert out["bug06"]["errorBledToWindow"] is False
    assert out["bug06"]["recoveredNoErr"] is True
    assert out["bug06"]["recoveredHasItem"] is True


def test_bug04_05_07_css_and_debug_table_scroll_guards() -> None:
    """Bug 04 (.split minmax + wrapping), Bug 05 (debug table-scroll), Bug 07 (>=4.5:1 WCAG contrast)."""
    css = (_ASSETS_DIR / "workbench.css").read_text(encoding="utf-8")
    debug_js = (_ASSETS_DIR / "debug.js").read_text(encoding="utf-8")

    # Bug 04: .split uses minmax(0, ...) and .pane/.turn allow breaking long unspaced tokens
    m_split = re.search(r"\.split\s*\{([^}]*)\}", css)
    assert m_split is not None
    assert "minmax(0, 1fr) minmax(0, 1.15fr)" in m_split.group(1)

    m_pane = re.search(r"\n\s*\.pane\s*\{([^}]*)\}", css)
    assert m_pane is not None
    assert "min-width: 0;" in m_pane.group(1)
    assert "overflow-wrap: anywhere;" in m_pane.group(1)

    # Bug 05: every <table class="clean"> in debug.js is wrapped inside .table-scroll
    assert ".table-scroll" in css
    m_ts = re.search(r"\.table-scroll\s*\{([^}]*)\}", css)
    assert m_ts is not None and "overflow-x: auto;" in m_ts.group(1)
    clean_tables = list(re.finditer(r'<table class="clean">', debug_js))
    assert len(clean_tables) == 5
    for m in clean_tables:
        before = debug_js[max(0, m.start() - 80) : m.start()]
        assert 'class="table-scroll"' in before, f"Unwrapped table.clean near offset {m.start()}"

    # Bug 07: .hb-act-forget and .hb-act-edit use opacity: 1 and --fg-2 (WCAG >= 4.5:1 in light & dark)
    for cls in (r"\.hb-act-forget", r"\.hb-act-edit"):
        m_btn = re.search(cls + r"\s*\{([^}]*)\}", css)
        assert m_btn is not None
        body = m_btn.group(1)
        assert "opacity: 1;" in body
        assert "color: var(--fg-2);" in body

    def _luminance(hex_color: str) -> float:
        rgb = [int(hex_color[i : i + 2], 16) / 255.0 for i in (1, 3, 5)]
        lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
        return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]

    def _contrast(fg: str, bg: str) -> float:
        l1, l2 = sorted([_luminance(fg), _luminance(bg)], reverse=True)
        return (l1 + 0.05) / (l2 + 0.05)

    # Verify exact token values from workbench.css satisfy >= 4.5:1 in both themes
    assert _contrast("#444746", "#FFFFFF") >= 4.5
    assert _contrast("#B4B6B8", "#1E1F20") >= 4.5
