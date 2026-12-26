"""Regression tests for PR 3: REC-274 (Clipboard collections/star) & REC-279 (GitHub tool connector)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from context_collectors.clipcontext import ClipContextCollector
from context_collectors.runtime import DirectHubSink, HubCheckpointStore
from context_eval.plugin_manager import ConnectorManifest
from context_eval.workbench import _render_workbench_html, create_workbench_app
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


def test_pr3_css_js_and_status_only_manifest_schema() -> None:
    node_bin = shutil.which("node")
    assert node_bin
    for js_file in ("channels.js", "core.js", "agents_plugins.js"):
        chk = subprocess.run([node_bin, "--check", str(_ASSETS_DIR / js_file)], capture_output=True, text=True, timeout=10.0)
        assert chk.returncode == 0, chk.stderr

    js_src = _CHANNELS_JS.read_text(encoding="utf-8")
    assert not re.search(r"\bon(?:click|change|input|keydown|dblclick|submit)\s*=", js_src, re.IGNORECASE)

    css = _CSS_PATH.read_text(encoding="utf-8")
    assert css.count("{") == css.count("}")
    for token in (
        ".ch-clip-star",
        ".ch-clip-board-chip",
        ".ch-tool-status-card",
        ".ch-tool-recent-row",
    ):
        assert token in css, f"Missing PR3 CSS rule: {token}"

    # Platform-neutral status_only view allowed on any tool connector manifest
    m = ConnectorManifest(
        id="tool.sample",
        name="Sample Tool Connector",
        version="0.1.0",
        source_namespace="tool.sample",
        ui_views=["status_only"],
    )
    assert m.ui_views == ["status_only"]


def test_rec274_clipcontext_collections_sidecar_live_update_and_star_api(tmp_path: Path) -> None:
    """ClipContext Raw/collections.json propagates pins & boards onto immutable chunks + local star API overrides."""
    raw_dir = tmp_path / "ClipContext" / "Raw"
    chunks_dir = raw_dir / "chunks"
    chunks_dir.mkdir(parents=True)
    chunk_items = [
        {
            "id": "raw-ev-1",
            "originHistoryID": "hist-uuid-1",
            "title": "Design System Notes",
            "text": "Keep cards calm single-layer.",
            "application": "com.apple.Notes",
            "firstCopiedAt": "2026-12-15T10:00:00Z",
            "lastCopiedAt": "2026-12-15T10:00:00Z",
            "numberOfCopies": 1,
        },
        {
            "id": "raw-ev-2",
            "originHistoryID": "hist-uuid-2",
            "title": "Transient Copy",
            "text": "Temporary pasted command",
            "application": "com.apple.Terminal",
            "firstCopiedAt": "2026-12-15T10:05:00Z",
            "lastCopiedAt": "2026-12-15T10:05:00Z",
            "numberOfCopies": 1,
        },
    ]
    chunk_bytes = json.dumps({"items": chunk_items, "itemCount": 2}).encode("utf-8")
    chunk_path = chunks_dir / "00000000.json"
    chunk_path.write_bytes(chunk_bytes)
    chunk_sha = hashlib.sha256(chunk_bytes).hexdigest()
    manifest_path = raw_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "deviceID": "dev-rec274",
                "archiveID": "arch-rec274",
                "revision": 1,
                "itemCount": 2,
                "chunks": [{"file": "00000000.json", "itemCount": 2, "sha256": chunk_sha}],
            }
        ),
        encoding="utf-8",
    )

    hub_dir = tmp_path / "hub"
    store = HubStore(hub_dir)
    sink = DirectHubSink(store)
    cp_store = HubCheckpointStore(store)
    collector = ClipContextCollector(
        snapshot_path=tmp_path / "nonexistent-snapshot.json",
        raw_manifest_path=manifest_path,
        intercept_api_keys=False,
    )

    # 1. Initial sync with no collections.json -> 0 saved, 2 history -> saved=auto resolves to history
    r1 = collector.sync(sink, cp_store)
    assert r1.created == 2
    client = TestClient(create_workbench_app(hub_dir, enable_plugin_scheduler=False))
    resp0 = client.get("/api/channels/source/clipboard/events?saved=auto").json()
    assert resp0["stats"]["saved_count"] == 0
    assert resp0["stats"]["history_count"] == 2
    assert resp0["stats"]["resolved_tab"] == "history"
    assert len(resp0["items"]) == 2

    # 2. Malformed collections.json fails closed without breaking chunk sync
    collections_path = raw_dir / "collections.json"
    collections_path.write_text("{corrupt json", encoding="utf-8")
    r_bad = collector.sync(sink, cp_store)
    assert r_bad.status != "error"

    # 3. Valid collections.json adds hist-uuid-1 to board "Research" & pins it WITHOUT changing manifest or chunk SHA!
    collections_path.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "updatedAt": "2026-12-15T10:10:00Z",
                "pinnedItemIDs": ["HIST-UUID-1"],
                "boards": [
                    {"id": "b1", "name": "Research", "color": "blue", "itemIDs": ["hist-uuid-1"]},
                ],
            }
        ),
        encoding="utf-8",
    )
    r2 = collector.sync(sink, cp_store)
    assert r2.events_emitted == 1

    # saved=auto now resolves to "saved" and exposes board counts
    resp1 = client.get("/api/channels/source/clipboard/events?saved=auto").json()
    assert resp1["stats"]["saved_count"] == 1
    assert resp1["stats"]["history_count"] == 1
    assert resp1["stats"]["resolved_tab"] == "saved"
    assert resp1["stats"]["boards"] == {"Research": 1}
    assert len(resp1["items"]) == 1
    saved_item = resp1["items"][0]
    assert saved_item["is_saved"] is True
    assert saved_item["pinned"] is True
    assert saved_item["shelf_boards"] == ["Research"]

    # Board filter returns matching saved item
    resp_b = client.get("/api/channels/source/clipboard/events?saved=saved&board=Research").json()
    assert len(resp_b["items"]) == 1 and resp_b["items"][0]["id"] == saved_item["id"]

    # Simulate an existing protected item. Retired switches cannot override it on later imports.
    store.update_raw_privacy(saved_item["id"], "local_only", lock=True)
    priv_r = client.post(
        "/api/channels/source/event/privacy",
        json={"event_id": saved_item["id"], "tier": "local_only"},
    )
    assert priv_r.status_code == 410
    collections_path.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "updatedAt": "2026-12-15T10:12:00Z",
                "pinnedItemIDs": ["HIST-UUID-1"],
                "boards": [
                    {"id": "b1", "name": "Research", "color": "blue", "itemIDs": ["hist-uuid-1"]},
                    {"id": "b2", "name": "Specs", "color": "green", "itemIDs": ["hist-uuid-1"]},
                ],
            }
        ),
        encoding="utf-8",
    )
    collector.sync(sink, cp_store)
    resp_after_meta = client.get("/api/channels/source/clipboard/events?saved=saved").json()
    assert resp_after_meta["items"][0]["id"] == saved_item["id"]
    assert resp_after_meta["items"][0]["privacy_tier"] == "local_only"
    assert resp_after_meta["items"][0]["shelf_boards"] == ["Research", "Specs"]

    # 3c. Corrupting collections.json AFTER a prior valid sync MUST fail closed and preserve pins/boards
    collections_path.write_text("{broken after valid sync", encoding="utf-8")
    collector.sync(sink, cp_store)
    resp_after_corrupt = client.get("/api/channels/source/clipboard/events?saved=saved").json()
    assert resp_after_corrupt["stats"]["saved_count"] == 1
    assert resp_after_corrupt["items"][0]["id"] == saved_item["id"]
    assert resp_after_corrupt["items"][0]["shelf_boards"] == ["Research", "Specs"]

    # 3d. Deep-link ?saved=auto&focus_event_id=<history_id> MUST resolve to "history" even when saved_count > 0
    resp_hist0 = client.get("/api/channels/source/clipboard/events?saved=history").json()
    assert len(resp_hist0["items"]) == 1
    trans_id = resp_hist0["items"][0]["id"]
    resp_focus = client.get(f"/api/channels/source/clipboard/events?saved=auto&focus_event_id={trans_id}").json()
    assert resp_focus["stats"]["resolved_tab"] == "history"
    assert [it["id"] for it in resp_focus["items"]] == [trans_id]

    # 4. Local Raw Memory star API stars transient item and unstars saved item; stats.boards MUST exclude unstarred items!
    star_r = client.post("/api/channels/clipboard/star", json={"event_id": trans_id, "saved": True})
    assert star_r.status_code == 200
    assert star_r.json()["is_saved"] is True
    unstar_r = client.post("/api/channels/clipboard/star", json={"event_id": saved_item["id"], "saved": False})
    assert unstar_r.status_code == 200
    assert unstar_r.json()["is_saved"] is False

    resp2 = client.get("/api/channels/source/clipboard/events?saved=saved").json()
    assert [it["id"] for it in resp2["items"]] == [trans_id]
    assert resp2["stats"]["boards"] == {}


def test_rec274_clipboard_smart_tabs_and_rec279_github_status_only_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#channels/clipboard',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.__errs = [];
    win.__clipQueries = [];
    win.__starPosts = [];
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    const now = Date.now();

    win.fetch = async (url, opts = {}) => {
      const u = String(url);
      const body = opts && opts.body ? JSON.parse(String(opts.body)) : null;
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/channels/status')) {
        return ok({
          channels: [
            { source: 'browser', product_name: '浏览器', is_plugin: false, category: 'active', counts: { total: 5 }, ui_views: ['raw_stream'] },
            { source: 'clipboard', product_name: '剪贴板', collector_name: 'clipcontext', is_plugin: false, category: 'active', counts: { total: 3 }, ui_views: ['raw_stream'] },
            { source: 'dev.github', product_name: 'GitHub 开发活动', collector_name: 'github', is_plugin: false, category: 'builtin_official', builtin_official: true, unified_into: 'connectors', ui_views: ['status_only'], enabled: true, counts: { total: 12, shareable: 12, local_only: 0 } },
            { source: 'tool.custom', product_name: 'Custom CI Tool', is_plugin: true, category: 'plugin', ui_views: ['status_only'], enabled: true, counts: { total: 2 } },
          ],
          builtin_modules: [],
          im_sessions: [],
          doctors: { clipcontext: { available: true } },
        });
      }
      if (u.startsWith('/api/channels/source/clipboard/events')) {
        const parsed = new URL(u, 'http://127.0.0.1:8765');
        const savedParam = parsed.searchParams.get('saved') || 'all';
        win.__clipQueries.push(savedParam);
        const savedItems = [
          {
            id: 'clip_s1',
            source: 'clipboard',
            kind: 'copy',
            title: 'Architecture Spec\u21a9Line 2',
            body_text: 'Saved design note body.',
            clip_type: 'text',
            app_bundle: 'com.apple.Notes',
            privacy_tier: 'shareable',
            is_saved: true,
            pinned: true,
            shelf_boards: ['Research'],
            t_start: now - 5000,
            context: { number_of_copies: 2, shelf_boards: ['Research'] },
          },
        ];
        const histItems = [
          {
            id: 'clip_h1',
            source: 'clipboard',
            kind: 'copy',
            title: 'Temporary curl command',
            body_text: 'curl http://127.0.0.1:8765/health',
            clip_type: 'code',
            app_bundle: 'com.apple.Terminal',
            privacy_tier: 'shareable',
            is_saved: false,
            pinned: false,
            shelf_boards: [],
            t_start: now - 1000,
            context: { number_of_copies: 1 },
          },
        ];
        const items = savedParam === 'history' ? histItems : savedItems;
        return ok({
          total: 2,
          shareable: 2,
          local_only: 0,
          by_sub: { text: 1, code: 1 },
          stats: { saved_count: 1, history_count: 1, boards: { Research: 1 }, resolved_tab: savedParam === 'history' ? 'history' : 'saved' },
          items,
        });
      }
      if (u === '/api/channels/clipboard/star') {
        win.__starPosts.push(body);
        return ok({ ok: true, is_saved: body.saved });
      }
      if (u.startsWith('/api/channels/source/dev.github/events')) {
        return ok({
          total: 6,
          shareable: 6,
          local_only: 0,
          items: [
            { id: 'gh_1', source: 'dev.github', kind: 'pull_request', title: 'feat: channels redesign', url: 'https://github.com/org/repo/pull/66', privacy_tier: 'shareable', t_start: now - 2000, context: { repo: 'org/repo' } },
            { id: 'gh_2', source: 'dev.github', kind: 'issue', title: 'REC-279 status page', url: 'https://github.com/org/repo/issues/12', privacy_tier: 'shareable', t_start: now - 4000, context: { repo: 'org/repo' } },
          ],
        });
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

  // 1. Sidebar hides BOTH built-in dev.github AND community status_only tool.custom
  const sidebarChannels = Array.from(doc.querySelectorAll('#sidebarNav [data-tab="channels"]')).map((b) => b.dataset.channel);

  // 2. Clipboard smart default lands on ★ 收藏资料, uses single-row .ch-meta-strip (no .ctx-kv-grid), cleans ↩, hover-reveals copy
  const savedTabSelected = chTab.querySelector('[data-ch-action="set-clip-tab"][data-tab="saved"]')?.classList.contains('on');
  const clipHasCtxKv = Boolean(chTab.querySelector('.ctx-kv-grid'));
  const clipHasMetaStrip = Boolean(chTab.querySelector('.ch-meta-strip'));
  const clipTitleClean = !(chTab.querySelector('.ch-dhead-title-txt')?.textContent || '').includes('\u21a9');
  const clipCopy = chTab.querySelector('.mid-item .ch-hover-acts [data-action="copy-raw-body"]');
  const clipCopyInsideHover = Boolean(clipCopy);
  const copyKey = new w.KeyboardEvent("keydown", {key:"Enter", bubbles:true, cancelable:true});
  clipCopy.dispatchEvent(copyKey);
  const clipBoardChip = chTab.querySelector('.ch-clip-board-chip')?.textContent?.trim() || '';

  // Switch to 剪贴历史 and click ☆ 收藏
  chTab.querySelector('[data-ch-action="set-clip-tab"][data-tab="history"]').click();
  await new Promise((r) => setTimeout(r, 120));
  const histTabSelected = chTab.querySelector('[data-ch-action="set-clip-tab"][data-tab="history"]')?.classList.contains('on');
  chTab.querySelector('[data-ch-action="toggle-clip-star"]').click();
  await new Promise((r) => setTimeout(r, 80));

  // 3. Direct #channels/dev.github navigation renders lightweight single-column status page (NO .split-pane)
  w.switchTab('channels', 'dev.github');
  await new Promise((r) => setTimeout(r, 180));
  const ghHasStatusPage = Boolean(chTab.querySelector('[data-tool-status-page="dev.github"]'));
  const ghHasSplitPane = Boolean(chTab.querySelector('.split-pane'));
  const ghRecentCount = chTab.querySelectorAll('.ch-tool-recent-row').length;
  const ghFirstExtHref = chTab.querySelector('.ch-tool-recent-row a')?.getAttribute('href') || '';

  console.log(JSON.stringify({
    errs: w.__errs,
    sidebarChannels,
    clipQueries: w.__clipQueries,
    savedTabSelected,
    clipHasCtxKv,
    clipHasMetaStrip,
    clipTitleClean,
    clipCopyInsideHover, copyKeyClaimedByRow: copyKey.defaultPrevented,
    clipBoardChip,
    histTabSelected,
    starPosts: w.__starPosts,
    ghHasStatusPage,
    ghHasSplitPane,
    ghRecentCount,
    ghFirstExtHref,
  }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom(tmp_path, "rec274_279_p3", script)
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"
    assert out["sidebarChannels"] == [], "All raw channels are consolidated under Context Warehouse"
    assert "dev.github" not in out["sidebarChannels"]
    assert "tool.custom" not in out["sidebarChannels"]
    assert out["clipQueries"][0] == "auto"
    assert out["savedTabSelected"] is True
    assert out["clipHasCtxKv"] is False
    assert out["clipHasMetaStrip"] is True
    assert out["clipTitleClean"] is True
    assert out["clipCopyInsideHover"] is True
    assert out["copyKeyClaimedByRow"] is False
    assert out["clipBoardChip"] == "Research"
    assert out["histTabSelected"] is True
    assert out["starPosts"] == [{"event_id": "clip_h1", "saved": True}]
    assert out["ghHasStatusPage"] is True
    assert out["ghHasSplitPane"] is False
    assert out["ghRecentCount"] == 2
    assert out["ghFirstExtHref"] == "https://github.com/org/repo/pull/66"


def test_rec279_disabled_github_cold_load_renders_status_page_with_recent_items_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#channels/dev.github',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.__errs = [];
    win.__ghEventsFetched = 0;
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    const now = Date.now();
    win.fetch = async (url) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/channels/status')) {
        return ok({
          channels: [
            { source: 'browser', product_name: '浏览器', is_plugin: false, category: 'active', counts: { total: 5 }, ui_views: ['raw_stream'] },
          ],
          builtin_modules: [
            { source: 'dev.github', product_name: 'GitHub 开发活动', collector_name: 'github', category: 'builtin_official', builtin_official: true, unified_into: 'connectors', ui_views: ['status_only'], enabled: false, counts: { total: 2, shareable: 2, local_only: 0 } },
          ],
          im_sessions: [],
          doctors: {},
        });
      }
      if (u.startsWith('/api/channels/source/dev.github/events')) {
        win.__ghEventsFetched += 1;
        return ok({
          total: 2,
          shareable: 2,
          local_only: 0,
          items: [
            { id: 'gh_old_1', source: 'dev.github', kind: 'pull_request', title: 'Old PR archived', url: 'https://github.com/org/repo/pull/1', privacy_tier: 'shareable', t_start: now - 10000, context: { repo: 'org/repo' } },
          ],
        });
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
  console.log(JSON.stringify({
    errs: w.__errs,
    ghEventsFetched: w.__ghEventsFetched,
    hasStatusPage: Boolean(chTab.querySelector('[data-tool-status-page="dev.github"]')),
    hasDisabledBadge: chTab.textContent.includes('已关闭'),
    recentCount: chTab.querySelectorAll('.ch-tool-recent-row').length,
  }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom(tmp_path, "rec279_disabled_gh_cold", script)
    assert out["errs"] == []
    assert out["ghEventsFetched"] >= 1
    assert out["hasStatusPage"] is True
    assert out["hasDisabledBadge"] is True
    assert out["recentCount"] == 1
