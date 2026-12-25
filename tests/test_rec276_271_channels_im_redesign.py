"""Tests for REC-276 shared channel design primitives and REC-271 IM/session connector redesign."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from context_eval.workbench import _render_workbench_html, create_workbench_app
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore

_REPO_ROOT = Path(__file__).resolve().parents[1]
_ASSETS_DIR = _REPO_ROOT / "packages" / "eval" / "src" / "context_eval" / "workbench_assets"
_CSS_PATH = _ASSETS_DIR / "workbench.css"
_CHANNELS_JS = _ASSETS_DIR / "channels.js"


def _find_jsdom_node_modules() -> Path:
    candidates = [_REPO_ROOT / "extensions" / "browser" / "node_modules"]
    try:
        common = subprocess.check_output(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=str(_REPO_ROOT),
            text=True,
        ).strip()
        if common:
            common_path = Path(common)
            if not common_path.is_absolute():
                common_path = (_REPO_ROOT / common_path).resolve()
            candidates.append(common_path.parent / "extensions" / "browser" / "node_modules")
    except Exception:
        pass
    for c in candidates:
        if (c / "jsdom").exists():
            return c
    raise RuntimeError(f"jsdom not found in {candidates}")


def _run_jsdom(tmp_path: Path, name: str, script: str) -> dict:
    node_bin = shutil.which("node")
    assert node_bin, "node binary required for JSDOM tests"
    nm = _find_jsdom_node_modules()
    payload = tmp_path / f"{name}.json"
    payload.write_text(json.dumps({"html": _render_workbench_html(modular=False)}), encoding="utf-8")
    env = dict(os.environ)
    env["NODE_PATH"] = str(nm)
    proc = subprocess.run(
        [node_bin, "-e", script, str(payload)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30.0,
    )
    assert proc.returncode == 0, f"JSDOM {name} failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    return json.loads(lines[-1])


def test_rec276_shared_primitives_css_and_js_hygiene() -> None:
    node_bin = shutil.which("node")
    assert node_bin
    chk = subprocess.run([node_bin, "--check", str(_CHANNELS_JS)], capture_output=True, text=True, timeout=10.0)
    assert chk.returncode == 0, chk.stderr

    js_src = _CHANNELS_JS.read_text(encoding="utf-8")
    assert not re.search(r"\bon(?:click|change|input|keydown|dblclick|submit)\s*=", js_src, re.IGNORECASE)

    css = _CSS_PATH.read_text(encoding="utf-8")
    assert css.count("{") == css.count("}")
    for token in (
        ".mid-head.ch-rail-head",
        "body.native-macos .mid-head.ch-rail-head",
        ".detail-head.ch-dhead",
        "body.native-macos .detail-head.ch-dhead",
        ".detail-head.ch-dhead > .ch-dhead-l",
        ".mid-head .pop-menu.ch-filter-pop",
        ".pop-item.md-btn--danger",
        ".ch-meta-strip",
        ".ch-reading-card",
        ".ch-hover-acts",
        ".ch-im-stream",
        ".ch-im-msg",
        ".ch-proj-pill",
        ".ch-batch-check",
    ):
        assert token in css, f"Missing REC-276/271 CSS primitive: {token}"


def test_rec271_chat_allowlist_clear_project_and_preserve_redacted(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    store = HubStore(hub_dir)
    ts = now_ms()
    ing = store.ingest_event(
        RawEventIn(
            source="chat.sample",
            kind="message",
            t_start=ts,
            actor="Alex",
            content={"title": "Team Sync", "text": "Ship PR1 with clean project clear"},
            project="alpha-proj",
            context={"session_id": "sess_1", "session_name": "Team Sync"},
            privacy=Privacy(tier="local_only"),
            provenance=Provenance(connector="test", source_id="rec271_msg_1"),
        )
    )
    raw_id = ing["event"]["id"]
    with store._tx(True) as conn:
        conn.execute(
            "INSERT INTO episodes(id, title, summary, project, primary_source, t_start, t_end, status, privacy_tier, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("ep_1", "Sync Ep", "Summary", "alpha-proj", "chat.sample", ts, ts, "open", "local_only", ts, ts),
        )
        conn.execute("UPDATE raw_events SET episode_id=? WHERE id=?", ("ep_1", raw_id))

    client = TestClient(create_workbench_app(hub_dir, enable_plugin_scheduler=False))

    # 1. Bind new project with redacted tier -> updates raw_events, episodes, replaces stale anchor
    r1 = client.post(
        "/api/channels/chat/allowlist",
        json={
            "session_id": "sess_1",
            "allow": True,
            "project": "beta-proj",
            "clear_project": False,
            "tier": "redacted",
            "source": "chat.sample",
        },
    )
    assert r1.status_code == 200, r1.text
    d1 = r1.json()
    assert d1["allowlist"]["project_map"]["sess_1"] == "beta-proj"
    assert d1["allowlist"]["session_tiers"]["sess_1"] == "redacted"
    with store._tx(False) as conn:
        row = conn.execute("SELECT project, privacy_tier, event_json FROM raw_events WHERE id=?", (raw_id,)).fetchone()
        ep = conn.execute("SELECT project FROM episodes WHERE id=?", ("ep_1",)).fetchone()
        anchors = [
            a["anchor"]
            for a in conn.execute(
                "SELECT anchor FROM event_anchors WHERE event_id=? AND anchor LIKE 'project:%'", (raw_id,)
            ).fetchall()
        ]
    assert row["project"] == "beta-proj"
    assert row["privacy_tier"] == "redacted"
    assert json.loads(row["event_json"])["project"] == "beta-proj"
    assert ep["project"] == "beta-proj"
    assert anchors == ["project:beta-proj"]

    # 2. Clear project while keeping allow=True & tier="redacted" -> clears DB + anchors + project_map without escalating tier
    r2 = client.post(
        "/api/channels/chat/allowlist",
        json={
            "session_id": "sess_1",
            "allow": True,
            "project": None,
            "clear_project": True,
            "tier": "redacted",
            "source": "chat.sample",
        },
    )
    assert r2.status_code == 200, r2.text
    d2 = r2.json()
    assert "sess_1" not in d2["allowlist"]["project_map"]
    assert d2["allowlist"]["session_tiers"]["sess_1"] == "redacted"
    with store._tx(False) as conn:
        row2 = conn.execute("SELECT project, privacy_tier, event_json FROM raw_events WHERE id=?", (raw_id,)).fetchone()
        ep2 = conn.execute("SELECT project FROM episodes WHERE id=?", ("ep_1",)).fetchone()
        anchors2 = conn.execute(
            "SELECT anchor FROM event_anchors WHERE event_id=? AND anchor LIKE 'project:%'", (raw_id,)
        ).fetchall()
    assert row2["project"] is None
    assert row2["privacy_tier"] == "redacted"
    assert "project" not in json.loads(row2["event_json"])
    assert ep2["project"] is None
    assert anchors2 == []


def test_rec271_im_workspace_layout_inline_project_and_stream_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#channels/chat.sample',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.__errs = [];
    win.__allowPosts = [];
    win.__promotePosts = [];
    win.__copied = [];
    win.__confirmSawMenuHidden = null;
    win.confirm = () => {
      const m = win.document.querySelector('#tab-channels .ch-dhead-r .pop-menu');
      win.__confirmSawMenuHidden = Boolean(m && m.classList.contains('hidden'));
      return false;
    };
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.navigator.clipboard = { writeText: async (v) => { win.__copied.push(String(v)); } };
    const now = Date.now();

    win.fetch = async (url, opts = {}) => {
      const u = String(url);
      const body = opts && opts.body ? JSON.parse(String(opts.body)) : null;
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/channels/status')) {
        return ok({
          channels: [
            {
              source: 'chat.sample',
              plugin_id: 'chat.sample.conn',
              product_name: '社区会话连接器',
              is_plugin: true,
              ui_views: ['im_threads', 'social_feed', 'article_reader', 'other_feeds'],
              surface_labels: { chat: '会话', moments: '动态', articles: '文章', other: '其他' },
              capabilities: ['paste_import', 'archive_import'],
              daemon_status: { configured: true, running: true, pid: 4321 },
              actions: [{ id: 'sync', label: '同步会话' }],
              counts: { total: 42 },
            },
          ],
          chat_allowlist: {
            allow_sessions: ['sess_2'],
            session_tiers: { sess_2: 'redacted' },
            project_map: { sess_1: 'alpha-proj', sess_2: 'sec-proj' },
          },
          im_sessions: [
            { source: 'chat.other', session_id: 'sess_1', session_name: 'Other Connector Same ID', message_count: 3, privacy_tier: 'shareable', is_group: false, last_t_start: now - 5000 },
            { source: 'chat.sample', session_id: 'sess_1', session_name: 'Team Sync\\nCore', message_count: 18, privacy_tier: 'local_only', is_group: true, last_t_start: now - 10000 },
            { source: 'chat.sample', session_id: 'sess_2', session_name: 'Partner Desk', message_count: 7, privacy_tier: 'redacted', is_group: false, last_t_start: now - 20000 },
          ],
          doctors: {},
        });
      }
      if (u.includes('/api/channels/chat/session/sess_1/messages')) {
        return ok({
          items: [
            { id: 'msg_1', actor: 'Alex', text: 'Let us ship PR1 first.', t_start: now - 12000, privacy_tier: 'shareable', derived_count: 1 },
            { id: 'msg_2', actor: 'self', text: 'Agreed, keeping diffs scoped.', t_start: now - 10000, privacy_tier: 'local_only' },
          ],
        });
      }
      if (u.includes('/api/channels/chat/session/sess_2/messages')) {
        return ok({
          items: [
            { id: 'msg_r1', actor: 'Partner', text: 'Redacted partner note.', t_start: now - 8000, privacy_tier: 'shareable' },
          ],
        });
      }
      if (u.includes('/api/channels/chat/feeds')) {
        return ok({
          counts: { moments: 1, articles: 1, favorites: 0, channels: 0, miniprogram: 0 },
          items: [{ id: 'feed_1', surface: 'moments', author: 'Pat', title: 'Update', text: 'Feed body text', t_start: now - 5000, privacy_tier: 'local_only' }],
          articles: [{ id: 'art_1', surface: 'articles', account_name: 'Digest', title: 'Design Notes', text: 'Article body text', char_count: 420, chunk_count: 2, t_start: now - 3000, privacy_tier: 'shareable' }],
        });
      }
      if (u === '/api/channels/chat/allowlist') {
        win.__allowPosts.push(body);
        return ok({ ok: true });
      }
      if (u === '/api/channels/source/event/promote') {
        win.__promotePosts.push(body);
        return ok({ ok: true, privacy_tier: body.privacy_tier });
      }
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: {} });
      if (u.startsWith('/api/memory/atlas')) return ok({ memories: [], decisions: [], summary: {}, user_profile: {}, project_profiles: {} });
      if (u.startsWith('/api/agents/status')) return ok({ clients: [], connected_count: 0, installed_count: 0 });
      if (u.startsWith('/api/plugins')) return ok({ plugins: [], registries: [] });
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
  const chTab = doc.getElementById('tab-channels');

  // 1. Left rail has strictly 1 .md-seg (no double md-seg), no permanent batch bar, compact privacy popover
  const midHead = chTab.querySelector('.mid-head.ch-rail-head');
  const segCountInRail = midHead ? midHead.querySelectorAll('.md-seg').length : -1;
  const batchBarInitiallyHidden = !chTab.querySelector('.ch-batch-bar');
  const hasCompactSearchRow = Boolean(midHead && midHead.querySelector('.ch-search-row #imSessionSearchInput') && midHead.querySelector('.ch-search-row .ch-filter-btn'));

  // Toggle privacy popover and filter to shareable -> only sess_2 remains
  const filterBtn = chTab.querySelector('[data-ch-action="toggle-im-filter-menu"]');
  const filterHasPopup = filterBtn.getAttribute('aria-haspopup') === 'menu';
  filterBtn.click();
  const filterMenuOpen = Boolean(chTab.querySelector('.ch-filter-pop'));
  const filterItemRole = chTab.querySelector('.ch-filter-pop [data-filter="shareable"]')?.getAttribute('role') || '';
  chTab.querySelector('[data-ch-action="set-im-filter"][data-filter="shareable"]').click();
  const shareableSessionCount = chTab.querySelectorAll('#imMidList .mid-item').length;
  chTab.querySelector('[data-ch-action="toggle-im-filter-menu"]').click();
  chTab.querySelector('[data-ch-action="set-im-filter"][data-filter="all"]').click();

  // Toggle batch mode from header icon button (button[role=checkbox], zero nested <input>)
  chTab.querySelector('[data-ch-action="toggle-batch-mode"]').click();
  const batchBarOpen = Boolean(chTab.querySelector('.ch-batch-bar'));
  const batchUsesCheckboxButton = Boolean(chTab.querySelector('#imMidList button.mid-item[role="checkbox"]'));
  const batchHasNestedInput = Boolean(chTab.querySelector('#imMidList .mid-item input'));
  chTab.querySelector('[data-ch-action="toggle-batch-mode"]').click();

  // 2. Right detail: single-row .ch-dhead, editorial .ch-im-stream (no legacy .msg-item), no footer <input>
  const hasEditorialStream = Boolean(chTab.querySelector('.ch-im-stream')) && chTab.querySelectorAll('.ch-im-msg').length === 2;
  const hasLegacyBubbles = Boolean(chTab.querySelector('.msg-item'));
  const hasSelfMsg = Boolean(chTab.querySelector('.ch-im-msg.self'));
  const footerHasInput = Boolean(chTab.querySelector('.detail-foot input'));
  const headerCleanTitle = (chTab.querySelector('.ch-dhead-title')?.textContent || '').includes('Team Sync Core');

  // Inline project edit via clickable .ch-proj-pill + CJK IME Enter guard
  chTab.querySelector('.ch-proj-pill[data-ch-action="start-im-proj-edit"]').click();
  const projInp = doc.getElementById('imProjInlineInput');
  const projEditOpened = Boolean(projInp && projInp.value === 'alpha-proj' && projInp.getAttribute('aria-label') === '会话归属项目');
  projInp.value = 'beta-proj';
  projInp.dispatchEvent(new w.Event('input', { bubbles: true }));
  const imeEv = new w.KeyboardEvent('keydown', { key: 'Enter', bubbles: true });
  Object.defineProperty(imeEv, 'isComposing', { value: true });
  projInp.dispatchEvent(imeEv);
  const imeSkippedSubmit = w.__allowPosts.length === 0;
  chTab.querySelector('[data-ch-action="save-im-proj-inline"]').click();
  await new Promise((r) => setTimeout(r, 80));

  // Single message hover actions: copy & promote (fail-closed: local_only session overrides shareable msg & cross-connector collision)
  chTab.querySelector('[data-ch-action="copy-im-msg"][data-msg-id="msg_1"]').click();
  chTab.querySelector('[data-ch-action="promote-im-msg"][data-msg-id="msg_1"]').click();
  await new Promise((r) => setTimeout(r, 80));
  const derivedTextAfterPromote = chTab.querySelector('[data-msg-id="msg_1"] .ch-derived-pill')?.textContent || '';

  // Detail ⋯ menu isolates delete & merge, and dismisses on copy-session-ctx & delete-im-session
  const deleteHiddenInitially = Boolean(chTab.querySelector('.ch-dhead-r .pop-menu.hidden [data-action="delete-im-session"]'));
  chTab.querySelector('[data-ch-action="toggle-im-detail-more"]').click();
  const detailMoreVisible = Boolean(chTab.querySelector('.ch-dhead-r .pop-menu:not(.hidden) [data-action="delete-im-session"]'));
  chTab.querySelector('.ch-dhead-r .pop-menu [data-action="copy-session-ctx"]').click();
  const menuClosedAfterCopy = Boolean(chTab.querySelector('.ch-dhead-r .pop-menu.hidden'));
  chTab.querySelector('[data-ch-action="toggle-im-detail-more"]').click();
  chTab.querySelector('.ch-dhead-r .pop-menu [data-action="delete-im-session"]').click();
  const menuClosedBeforeDeleteConfirm = Boolean(w.__confirmSawMenuHidden);
  chTab.querySelector('[data-ch-action="toggle-im-detail-more"]').click();
  chTab.querySelector('[data-ch-action="toggle-merge-im"]').click();
  const mergeBarVisible = Boolean(chTab.querySelector('.ch-inline-bar'));

  // Open redacted session (sess_2): clearing project sends clear_project=true & preserves tier='redacted'; promote sends redacted
  chTab.querySelector('#imMidList [data-session-id="sess_2"]').click();
  await new Promise((r) => setTimeout(r, 120));
  chTab.querySelector('.ch-proj-pill[data-ch-action="start-im-proj-edit"]').click();
  const projInp2 = doc.getElementById('imProjInlineInput');
  projInp2.value = '';
  projInp2.dispatchEvent(new w.Event('input', { bubbles: true }));
  chTab.querySelector('[data-ch-action="save-im-proj-inline"]').click();
  await new Promise((r) => setTimeout(r, 80));
  chTab.querySelector('[data-ch-action="promote-im-msg"][data-msg-id="msg_r1"]').click();
  await new Promise((r) => setTimeout(r, 80));

  // Non-chat feed surface renders .ch-reading-card & isolated delete
  chTab.querySelector('[data-ch-action="set-im-surface"][data-surface="articles"]').click();
  await new Promise((r) => setTimeout(r, 120));
  const feedHasReadingCard = Boolean(chTab.querySelector('.ch-reading-card')) && (chTab.querySelector('.ch-reading-card')?.textContent || '').includes('Article body text');
  const feedDeleteInMenu = Boolean(chTab.querySelector('.ch-dhead-r .pop-menu [data-ch-action="delete-im-feed"]'));

  console.log(JSON.stringify({
    errs: w.__errs,
    segCountInRail,
    batchBarInitiallyHidden,
    hasCompactSearchRow,
    filterHasPopup,
    filterMenuOpen,
    filterItemRole,
    shareableSessionCount,
    batchBarOpen,
    batchUsesCheckboxButton,
    batchHasNestedInput,
    hasEditorialStream,
    hasLegacyBubbles,
    hasSelfMsg,
    footerHasInput,
    headerCleanTitle,
    projEditOpened,
    imeSkippedSubmit,
    allowPosts: w.__allowPosts,
    copied: w.__copied,
    promotePosts: w.__promotePosts,
    derivedTextAfterPromote,
    deleteHiddenInitially,
    detailMoreVisible,
    menuClosedAfterCopy,
    menuClosedBeforeDeleteConfirm,
    mergeBarVisible,
    feedHasReadingCard,
    feedDeleteInMenu,
  }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom(tmp_path, "rec271_im_redesign", script)
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"
    assert out["segCountInRail"] == 1
    assert out["batchBarInitiallyHidden"] is True
    assert out["hasCompactSearchRow"] is True
    assert out["filterHasPopup"] is True
    assert out["filterMenuOpen"] is True
    assert out["filterItemRole"] == "menuitemradio"
    assert out["shareableSessionCount"] == 1
    assert out["batchBarOpen"] is True
    assert out["batchUsesCheckboxButton"] is True
    assert out["batchHasNestedInput"] is False
    assert out["hasEditorialStream"] is True
    assert out["hasLegacyBubbles"] is False
    assert out["hasSelfMsg"] is True
    assert out["footerHasInput"] is False
    assert out["headerCleanTitle"] is True
    assert out["projEditOpened"] is True
    assert out["imeSkippedSubmit"] is True
    assert out["allowPosts"] == [
        {
            "session_id": "sess_1",
            "allow": False,
            "project": "beta-proj",
            "clear_project": False,
            "tier": "local_only",
            "source": "chat.sample",
        },
        {
            "session_id": "sess_2",
            "allow": True,
            "project": None,
            "clear_project": True,
            "tier": "redacted",
            "source": "chat.sample",
        },
    ]
    assert out["copied"][0] == "Let us ship PR1 first."
    assert len(out["promotePosts"]) == 2
    assert out["promotePosts"][0]["event_id"] == "msg_1"
    assert out["promotePosts"][0]["privacy_tier"] == "local_only"
    assert out["promotePosts"][0]["project"] == "alpha-proj"
    assert "2" in out["derivedTextAfterPromote"]
    assert out["promotePosts"][1]["event_id"] == "msg_r1"
    assert out["promotePosts"][1]["privacy_tier"] == "redacted"
    assert out["deleteHiddenInitially"] is True
    assert out["detailMoreVisible"] is True
    assert out["menuClosedAfterCopy"] is True
    assert out["menuClosedBeforeDeleteConfirm"] is True
    assert out["mergeBarVisible"] is True
    assert out["feedHasReadingCard"] is True
    assert out["feedDeleteInMenu"] is True
