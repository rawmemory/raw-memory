"""Tests for Context Warehouse (2-Ring Morandi Sunburst + 30-Day Heartbeat Trackers) and Debug-in-Settings."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import time
from pathlib import Path

from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_hub.models import RawEventIn
from context_hub.store import HubStore

_REPO_ROOT = Path(__file__).resolve().parents[1]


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


def _make_event(
    *,
    source: str,
    source_id: str,
    text: str,
    privacy_tier: str = "shareable",
    t_start: int | None = None,
    valid_until: int | None = None,
    context: dict | None = None,
) -> RawEventIn:
    now = int(t_start if t_start is not None else time.time() * 1000)
    return RawEventIn.model_validate(
        {
            "source": source,
            "connector": source,
            "source_id": source_id,
            "kind": "note",
            "t_start": now,
            "t_end": now,
            "t_observed": now,
            "title": text[:40],
            "content": {"text": text},
            "privacy": {"tier": privacy_tier},
            "provenance": {"connector": source, "source_id": source_id, "locator": f"{source}:{source_id}"},
            "valid_until": valid_until,
            "context": context or {},
        }
    )


def test_warehouse_index_and_effective_context_api(tmp_path: Path) -> None:
    store = HubStore(tmp_path)
    now_ms = int(time.time() * 1000)
    day_ms = 86_400_000

    # Verify covering partial index exists and is used by SQLite query planner
    conn = sqlite3.connect(str(tmp_path / "hub.sqlite3"))
    idx_names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
    plan_rows = conn.execute(
        """EXPLAIN QUERY PLAN
           SELECT source, COUNT(*),
                  SUM(CASE WHEN privacy_tier != 'local_only' THEN 1 ELSE 0 END),
                  SUM(COALESCE(body_char_len, 0))
           FROM raw_events
           WHERE deleted = 0
           GROUP BY source"""
    ).fetchall()
    conn.close()
    assert "idx_raw_warehouse_stats" in idx_names
    assert any("COVERING INDEX idx_raw_warehouse_stats" in str(r) for r in plan_rows)

    # Populate varied sources: substantive shareable, short noise, local_only, expired, and future calendar
    store.ingest_event(_make_event(
        source="ai_chat", source_id="ai-1",
        text="This is a substantive AI engineering conversation turn with enough context.",
        t_start=now_ms - 60_000,
    ))
    store.ingest_event(_make_event(
        source="ai_chat", source_id="ai-short",
        text="ok",
        t_start=now_ms - day_ms,
    ))
    store.ingest_event(_make_event(
        source="clipboard", source_id="clip-1",
        text="Substantive saved architecture notes from clipboard archive.",
        t_start=now_ms - 120_000,
    ))
    store.ingest_event(_make_event(
        source="clipboard", source_id="clip-priv",
        text="Private local-only clipboard text that stays sealed on device.",
        privacy_tier="local_only",
        t_start=now_ms - 180_000,
    ))
    store.ingest_event(_make_event(
        source="dev.github", source_id="gh-live",
        text="PR #101: Add fast covering index for Context Warehouse Sunburst.",
        t_start=now_ms - 300_000,
        valid_until=now_ms + 7 * day_ms,
    ))
    store.ingest_event(_make_event(
        source="dev.github", source_id="gh-expired",
        text="Old expired GitHub pull request snapshot beyond TTL.",
        t_start=now_ms - 20 * day_ms,
        valid_until=now_ms - 10_000,
    ))
    # Future-dated calendar event must not falsely mark "实时"
    store.ingest_event(_make_event(
        source="calendar.local", source_id="cal-future",
        text="Team Sync",
        t_start=now_ms + 5 * day_ms,
        valid_until=now_ms + 6 * day_ms,
    ))

    app = create_workbench_app(tmp_path, enable_plugin_scheduler=False)
    client = TestClient(app)
    resp = client.get("/api/channels/warehouse-summary")
    assert resp.status_code == 200, resp.text
    payload = resp.json()

    by_src = {s["source"]: s for s in payload["sources"]}
    assert "vault" not in by_src
    assert by_src["ai_chat"]["total"] == 2
    assert by_src["ai_chat"]["effective"] == 1
    assert by_src["ai_chat"]["filtered_short"] == 1
    assert len(by_src["ai_chat"]["days_30"]) == 30
    assert len(by_src["ai_chat"]["heartbeats"]["24h"]) == 24
    assert len(by_src["ai_chat"]["heartbeats"]["7d"]) == 28
    assert len(by_src["ai_chat"]["heartbeats"]["30d"]) == 30
    # With only ~2 recent days of data, adaptive window MUST zoom into 24h/7d rather than sparse 30d
    assert payload["recommended_window"] in ("24h", "7d")

    assert by_src["clipboard"]["total"] == 2
    assert by_src["clipboard"]["effective"] == 1
    assert by_src["clipboard"]["local_only"] == 1

    assert by_src["dev.github"]["total"] == 2
    assert by_src["dev.github"]["effective"] == 1
    assert by_src["dev.github"]["expired"] == 1

    assert by_src["calendar.local"]["total"] == 1
    assert by_src["calendar.local"]["effective"] == 1
    assert by_src["calendar.local"]["health_label"] != "实时"

    assert payload["total_events"] == 7
    assert payload["effective_events"] == 4
    assert payload["streak_days"] >= 2
    # Future-dated calendar event (now + 5d) MUST NOT inflate week_new_events (only the 5 past/today items within 7d)
    assert payload["week_new_events"] == 5

    # Pause a built-in module via real /api/channels/builtin-modules endpoint -> must stay visible as "paused"
    r_off = client.post("/api/channels/builtin-modules", json={"source": "dev.github", "enabled": False})
    assert r_off.status_code == 200, r_off.text
    p_paused = client.get("/api/channels/warehouse-summary?refresh=true").json()
    paused_by_src = {s["source"]: s for s in p_paused["sources"]}
    assert "dev.github" in paused_by_src
    assert paused_by_src["dev.github"]["enabled"] is False
    assert paused_by_src["dev.github"]["health_state"] == "paused"
    assert paused_by_src["dev.github"]["health_label"] == "已暂停"

    # Re-enable it -> returns to active state
    r_on = client.post("/api/channels/builtin-modules", json={"source": "dev.github", "enabled": True})
    assert r_on.status_code == 200, r_on.text
    p_resumed = client.get("/api/channels/warehouse-summary?refresh=true").json()
    resumed_by_src = {s["source"]: s for s in p_resumed["sources"]}
    assert resumed_by_src["dev.github"]["enabled"] is True
    assert resumed_by_src["dev.github"]["health_state"] != "paused"

    # Latest collector_status error row wins (ORDER BY updated_at ASC) and sets health_state="warn"
    conn_w = sqlite3.connect(str(tmp_path / "hub.sqlite3"))
    conn_w.execute(
        "INSERT OR REPLACE INTO collector_status (collector, source, status, message, updated_at) VALUES (?, ?, ?, ?, ?)",
        ("clip_old", "clipboard", "ok", "all good", now_ms - 5000),
    )
    conn_w.execute(
        "INSERT OR REPLACE INTO collector_status (collector, source, status, message, updated_at) VALUES (?, ?, ?, ?, ?)",
        ("clip_new", "clipboard", "error", "Accessibility permission missing", now_ms - 1000),
    )
    conn_w.commit()
    conn_w.close()
    p_warn = client.get("/api/channels/warehouse-summary?refresh=true").json()
    warn_by_src = {s["source"]: s for s in p_warn["sources"]}
    assert warn_by_src["clipboard"]["health_state"] == "warn"
    assert "Accessibility permission missing" in warn_by_src["clipboard"]["health_message"]


def test_warehouse_sunburst_settings_debug_isolation_jsdom(tmp_path: Path) -> None:
    """Verify Warehouse Sunburst + 30-day Heartbeats, zero raw text in normal config modal, and Debug tucked inside Settings."""
    app = create_workbench_app(tmp_path, enable_plugin_scheduler=False)
    html = TestClient(app).get("/").text
    data_file = tmp_path / "payload.json"
    data_file.write_text(json.dumps({"html": html}), encoding="utf-8")

    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const data = JSON.parse(fs.readFileSync(process.argv[2], 'utf-8'));

const warehousePayload = {
  total_events: 120,
  effective_events: 90,
  effective_rate: 0.75,
  local_only_events: 20,
  total_chars: 180000,
  effective_chars: 145000,
  streak_days: 12,
  week_new_events: 34,
  distilled_memories: 15,
  sources: [
    {
      source: 'ai_chat', product_name: 'AI 对话', icon: 'ai_chat',
      is_plugin: false, builtin_official: true, enabled: true, category: 'core', ui_views: ['ai_chat'],
      total: 80, effective: 76, effective_rate: 0.95, local_only: 0, expired: 0, filtered_short: 4,
      total_chars: 140000, effective_chars: 135000, health_state: 'live', health_label: '实时', health_message: '',
      active_days_30: 25, days_30: Array.from({length: 30}, (_, i) => ({date: `2026-12-${String(i+1).padStart(2,'0')}`, count: 2, level: 2})),
      im_summary: null
    },
    {
      source: 'im_demo', product_name: '即时通讯插件', icon: 'chat',
      is_plugin: true, builtin_official: false, enabled: true, category: 'plugin', ui_views: ['im_threads'],
      total: 40, effective: 14, effective_rate: 0.35, local_only: 20, expired: 0, filtered_short: 6,
      total_chars: 40000, effective_chars: 10000, health_state: 'ok', health_label: '5 分钟前', health_message: '',
      active_days_30: 20, days_30: Array.from({length: 30}, (_, i) => ({date: `2026-12-${String(i+1).padStart(2,'0')}`, count: 1, level: 1})),
      im_summary: { total_sessions: 2, allowed_sessions: 1, local_only_sessions: 1 }
    }
  ]
};

const channelsPayload = {
  channels: [
    { source: 'ai_chat', product_name: 'AI 对话', enabled: true, toggleable: true, is_plugin: false, builtin_official: true, collector_name: 'ai_chat', ui_views: ['ai_chat'], counts: { total: 80, shareable: 80, local_only: 0 } },
    {
      source: 'im_demo', product_name: '即时通讯插件', enabled: true, is_plugin: true, builtin_official: false,
      plugin_id: 'im-demo', ui_views: ['im_threads'], actions: [{ id: 'sync_now', label: '立即同步' }],
      counts: { total: 40, shareable: 14, local_only: 20 }
    },
    {
      source: 'tool_demo', product_name: '开发工具插件', enabled: true, is_plugin: true, builtin_official: false,
      plugin_id: 'tool-demo', ui_views: ['status_only'], actions: [{ id: 'sync_items', label: '同步' }],
      settings_schema: [
        { key: 'repos', label: '仓库列表', type: 'string_list', default: ['org/a'] },
        { key: 'paths', label: '多行路径', type: 'text', default: ['/tmp/a'] },
        { key: 'mode', label: '模式', type: 'select', options: ['fast', 'full'], default: 'fast' },
        { key: 'api_token', label: '令牌', type: 'text', default: 'tok-init' },
        { key: 'max_days', label: '回溯天数', type: 'integer', default: 14 },
        { key: 'include_drafts', label: '包含草稿', type: 'boolean', default: true }
      ],
      config: { repos: ['org/a', 'org/b'], paths: ['/tmp/a', '/tmp/b'], mode: 'full', api_token: 'tok-init', include_drafts: true },
      counts: { total: 5, shareable: 5, local_only: 0 }
    }
  ],
  builtin_modules: [],
  plugins: [],
  doctors: {},
  chat_allowlist: { allow_sessions: ['sess-1'], project_map: { 'sess-1': 'AlphaProj' } },
  im_sessions: [
    { source: 'im_demo', session_id: 'sess-1', session_name: 'Design Room', is_group: true, message_count: 14, privacy_tier: 'shareable' },
    { source: 'im_demo', session_id: 'sess-2', session_name: 'Private Thread', is_group: false, message_count: 26, privacy_tier: 'local_only' }
  ]
};

const apiCalls = [];

const dom = new JSDOM(data.html, {
  url: 'http://127.0.0.1:8765/#warehouse',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.__errs = [];
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.fetch = async (url, init) => {
      const u = String(url);
      const method = (init && init.method) || 'GET';
      let reqBody = null;
      if (init && init.body) {
        try { reqBody = JSON.parse(init.body); } catch (_) { reqBody = init.body; }
      }
      if (method !== 'GET') apiCalls.push({ method, url: u, body: reqBody });
      let body = { ok: true };
      if (u.includes('/api/channels/warehouse-summary')) body = warehousePayload;
      else if (u.includes('/api/channels/status')) body = channelsPayload;
      else if (u.includes('/api/channels/ai-chat/sessions')) body = { sessions: [], providers: {}, total: 0 };
      else if (u.includes('/api/channels/chat/feeds')) body = { items: [] };
      else if (u.includes('/api/plugins')) body = { ok: true, plugins: [], registries: [] };
      else if (u.includes('/api/agents/status')) body = { clients: [] };
      else if (u.includes('/api/vault/status')) body = { unlocked: false };
      else if (u.includes('/api/debug/overview')) body = { projects: [] };
      else if (u.includes('/api/debug/benchmarks')) body = { runs: [] };
      else if (u.includes('/api/v1/app/update')) body = { current_version: '0.5.0', update_available: false };
      else if (u.includes('/api/telemetry/status')) body = { enabled: false, should_show_upgrade_invite: false };
      return { ok: true, status: 200, json: async () => body, text: async () => JSON.stringify(body) };
    };
  }
});

(async () => {
  await new Promise((r) => setTimeout(r, 260));
  const w = dom.window;
  const doc = w.document;
  const st = w.eval('STATE');
  st.channels = channelsPayload;
  st.warehouse = warehousePayload;
  w.switchTab('warehouse');

  const petals = doc.querySelectorAll('#whSunburstSvg .wh-petal').length;
  const hbTiles = doc.querySelectorAll('#tab-warehouse .wh-row').length;
  const hbBars = doc.querySelectorAll('#tab-warehouse .wh-bar').length;
  const whText = doc.getElementById('tab-warehouse')?.textContent || '';

  // Switch adaptive heartbeat window (24h / 7d / 30d)
  doc.querySelector('#tab-warehouse [data-wh-action="set-win"][data-win="24h"]')?.click();
  const winAfter24h = st.warehouseWindow;
  doc.querySelector('#tab-warehouse [data-wh-action="set-win"][data-win="30d"]')?.click();

  // Hover focus & whitespace reset
  const firstPetal = doc.querySelector('#whSunburstSvg .wh-petal');
  firstPetal.dispatchEvent(new w.MouseEvent('mouseover', { bubbles: true }));
  const dimmedOnHover = doc.querySelectorAll('#tab-warehouse .wh-row.dim').length;
  doc.querySelector('#tab-warehouse .wh-hero-card').dispatchEvent(new w.MouseEvent('mouseover', { bubbles: true }));
  const dimmedAfterEmptyMove = doc.querySelectorAll('#tab-warehouse .wh-row.dim').length;

  // Keyboard Enter on unified row opens config modal
  const imTile = doc.querySelector('#tab-warehouse .wh-row[data-sid="im_demo"]');
  imTile.dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
  const cfgHidden = doc.getElementById('whConfigModal')?.classList.contains('hidden');
  const cfgText = doc.getElementById('whConfigModalBody')?.textContent || '';
  const imSwitches = doc.querySelectorAll('#whConfigModalBody [data-wh-cfg-action="toggle-im-session"]').length;

  // Toggle IM session -> must send source, tier, and preserved project
  doc.querySelector('#whConfigModalBody [data-wh-cfg-action="toggle-im-session"][data-session-id="sess-1"]')?.click();
  // Sync IM plugin -> must call /api/plugins/im-demo/action/sync_now (NOT /run)
  doc.querySelector('#whConfigModalBody [data-wh-cfg-action="sync-one"]')?.click();
  await new Promise((r) => setTimeout(r, 40));
  w.closeWarehouseConfig();

  // Built-in toggle calls /api/channels/builtin-modules
  w.openWarehouseConfig('ai_chat');
  doc.querySelector('#whConfigModalBody [data-wh-cfg-action="toggle-builtin"]')?.click();
  await new Promise((r) => setTimeout(r, 40));
  w.closeWarehouseConfig();

  // Plugin schema config modal: password input masked, string_list & text-array preserved as arrays, blank number omitted
  w.openWarehouseConfig('tool_demo');
  const tokenInputType = doc.querySelector('#whConfigModalBody [data-wh-cfg-field="api_token"]')?.getAttribute('type');
  const numInp = doc.querySelector('#whConfigModalBody [data-wh-cfg-field="max_days"]');
  if (numInp) numInp.value = '';
  doc.querySelector('#whConfigModalBody [data-wh-cfg-action="save-plugin-cfg"]')?.click();
  await new Promise((r) => setTimeout(r, 40));
  w.closeWarehouseConfig();

  // Footer must NOT have 调试; clicking 设置 opens Settings modal with Debug L0 Inspector entry
  const footText = doc.getElementById('sidebarFoot')?.textContent || '';
  doc.querySelector('#sidebarFoot [data-sb-action="open-settings"]')?.click();
  const settingsHidden = doc.getElementById('settingsModal')?.classList.contains('hidden');
  const settingsText = doc.getElementById('settingsModalBody')?.textContent || '';

  // Click "打开 L0 检验器 →" inside Settings -> enters #debug with L0 raw sub-tab active
  doc.querySelector('#settingsModal [data-settings-action="open-debug"][data-dsub="raw"]')?.click();
  const tabAfterDebug = st.tab;
  const debugSubAfter = st.debugSub;
  const debugRawHidden = doc.getElementById('tab-debug-raw')?.classList.contains('hidden');
  const debugRawChips = doc.querySelectorAll('#dbgRawBar [data-dbg-raw-src]').length;

  // Switching back to direct #channels clears #tab-debug-raw-stage (symmetric cleanup, no duplicate IDs)
  w.switchTab('channels', 'ai_chat');
  const debugStageAfterChannels = (doc.getElementById('tab-debug-raw-stage')?.innerHTML || '').trim();

  // REC-338: the capture toggle is independent of the last collector's permission report.
  const assert = require('node:assert/strict');
  const focus = {source: 'window', toggleable: true, enabled: true};
  st.channels = {channels: [focus]};
  st.warehouse = {sources: []};
  const dialog = doc.getElementById('whConfigModalBody');
  const capture = () => dialog.querySelector('[data-wh-cfg-action="toggle-builtin"]');
  w.openWarehouseConfig('window');
  assert.match(dialog.textContent, /等待采集状态/);
  const summary = {...focus, health_kind: 'permission_denied', health_label: '缺少辅助功能权限',
    window_accessibility: {trusted: false, needs_accessibility: true}};
  st.warehouse.sources = [summary];
  w._renderWarehouseConfigModal();
  assert.equal(capture().getAttribute('aria-checked'), 'true');
  assert.equal(capture().getAttribute('aria-label'), '启用窗口焦点采集');
  assert.match(capture().parentElement.textContent, /采集已开启/);
  assert.match(dialog.textContent, /最近采集未获辅助功能权限/);
  assert.match(dialog.textContent, /窗口标题/);
  assert.match(dialog.textContent, /系统设置/);
  summary.enabled = false;
  summary.health_label = '已暂停';
  w._renderWarehouseConfigModal();
  assert.equal(capture().getAttribute('aria-checked'), 'false');
  assert.match(capture().parentElement.textContent, /采集已关闭/);
  assert.doesNotMatch(dialog.textContent, /最近采集未获|系统设置/);
  Object.assign(summary, {enabled: true, health_label: '实时', health_kind: '',
    window_accessibility: {trusted: true, needs_accessibility: false}});
  w._renderWarehouseConfigModal();
  assert.match(dialog.textContent, /实时/);
  assert.doesNotMatch(dialog.textContent, /最近采集未获|系统设置/);
  w.closeWarehouseConfig();

  console.log(JSON.stringify({
    errs: w.__errs,
    petals,
    hbTiles,
    hbBars,
    winAfter24h,
    dimmedOnHover,
    dimmedAfterEmptyMove,
    whHasNoRawLink: !whText.includes('查看原文') && !whText.includes('检验 L0'),
    cfgHidden,
    cfgHasAllowlist: cfgText.includes('Design Room') && cfgText.includes('Private Thread'),
    cfgHasNoRawLink: !cfgText.includes('查看原文') && !cfgText.includes('检验 L0'),
    imSwitches,
    tokenInputType,
    apiCalls,
    footHasSettings: footText.includes('设置'),
    footHasNoDebug: !footText.includes('调试'),
    settingsHidden,
    settingsHasDebug: settingsText.includes('L0 原始采集检验器'),
    tabAfterDebug,
    debugSubAfter,
    debugRawHidden,
    debugRawChips,
    debugStageCleared: debugStageAfterChannels === '',
  }));
  process.exit(0);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    script_file = tmp_path / "run_wh.js"
    script_file.write_text(script, encoding="utf-8")
    env = dict(os.environ)
    env["NODE_PATH"] = str(_find_jsdom_node_modules())
    proc = subprocess.run(
        ["node", str(script_file), str(data_file)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["errs"] == [], f"JSDOM errors: {out['errs']}"
    assert out["petals"] >= 4
    assert out["hbTiles"] == 2
    assert out["hbBars"] == 60
    assert out["winAfter24h"] == "24h"
    assert out["dimmedOnHover"] >= 1
    assert out["dimmedAfterEmptyMove"] == 0
    assert out["whHasNoRawLink"] is True
    assert out["cfgHidden"] is False
    assert out["cfgHasAllowlist"] is True
    assert out["cfgHasNoRawLink"] is True
    assert out["imSwitches"] == 2
    assert out["tokenInputType"] == "password"

    calls = out["apiCalls"]
    assert not any(c["url"].endswith("/run") for c in calls)
    assert not any("/api/channels/builtin/" in c["url"] for c in calls)
    assert not any(c["url"].endswith(("/allowlist", "/privacy", "/batch-allow")) for c in calls)
    im_call = next(c for c in calls if c["url"] == "/api/channels/chat/exclusion")
    assert im_call["body"] == {"session_id": "sess-1", "excluded": True, "source": "im_demo"}
    sync_call = next(c for c in calls if c["url"] == "/api/plugins/im-demo/action/sync_now")
    assert sync_call["method"] == "POST"
    builtin_call = next(c for c in calls if c["url"] == "/api/channels/builtin-modules")
    assert builtin_call["body"] == {"source": "ai_chat", "enabled": False}
    cfg_call = next(c for c in calls if c["url"] == "/api/plugins/tool-demo/config")
    assert cfg_call["body"]["config"]["repos"] == ["org/a", "org/b"]
    assert cfg_call["body"]["config"]["paths"] == ["/tmp/a", "/tmp/b"]
    assert cfg_call["body"]["config"]["mode"] == "full"
    assert cfg_call["body"]["config"]["include_drafts"] is True
    assert "max_days" not in cfg_call["body"]["config"]

    assert out["footHasSettings"] is True
    assert out["footHasNoDebug"] is True
    assert out["settingsHidden"] is False
    assert out["settingsHasDebug"] is True
    assert out["tabAfterDebug"] == "debug"
    assert out["debugSubAfter"] == "raw"
    assert out["debugRawHidden"] is False
    assert out["debugRawChips"] == 3
    assert out["debugStageCleared"] is True


def test_rec290_warehouse_covering_indexes_swr_latency_and_warmup(tmp_path: Path, monkeypatch) -> None:
    """REC-290: Verify covering indexes (zero full scans), <50ms hot & SWR latency, embedded channels_status, and safe warmup/shutdown."""
    from context_hub.models import MemoryCurationIn

    monkeypatch.delenv("RAW_MEMORY_DISABLE_WARMUP", raising=False)

    store = HubStore(tmp_path)
    app = create_workbench_app(tmp_path, enable_plugin_scheduler=False)
    now_ms = int(time.time() * 1000)
    day_ms = 86_400_000

    # One active card, a pending review and an expired card. The legacy SQL table is not authoritative.
    ev_seed = store.ingest_event(
        _make_event(
            source="ai_chat",
            source_id="seed-mem-ev",
            text="Substantive architectural decision for covering index verification.",
            t_start=now_ms - 60_000,
        )
    )
    store.save_manual_memory(
        MemoryCurationIn(
            kind="fact",
            title="Covering index invariant",
            body="Warehouse queries must use covering indexes without full-table scans.",
            scope="global",
            evidence_ids=[ev_seed["event"]["id"]],
        ),
        author="owner",
        allow_local_only=True,
    )
    from context_hub.md_memory import MarkdownMemoryStore

    ms = MarkdownMemoryStore(tmp_path / "memory")
    ms.upsert_card(
        title="Pending review memory", body="A draft should not inflate distilled_memories.",
        evidence_ids=[ev_seed["event"]["id"]], status="needs_review", author="agent",
    )
    ms.upsert_card(
        title="Expired memory", body="An expired entry should not inflate distilled_memories.",
        evidence_ids=[ev_seed["event"]["id"]], expires_at="2020-01-01",
    )

    # Bulk-insert 4,000 realistic rows with multi-KB body_text directly into SQLite (no ANALYZE)
    conn = sqlite3.connect(str(tmp_path / "hub.sqlite3"))
    sources = ["ai_chat", "browser", "clipboard", "window", "voice", "calendar.local", "dev.github", "notes.obsidian"]
    big_body = "B" * 2400
    bulk_rows = []
    for i in range(4000):
        src = sources[i % len(sources)]
        t_val = now_ms - ((i + 1) * 900_000)
        is_browser = src == "browser"
        body = big_body if is_browser else ("Substantive context payload number " + str(i))
        bulk_rows.append(
            (
                f"ev_bulk_{i}",
                src,
                "browser-mv3" if is_browser else src,
                f"sid_bulk_{i}",
                "page_visit" if is_browser else "note",
                t_val,
                t_val,
                t_val,
                "user",
                "",
                "shareable" if (i % 5) else "local_only",
                f"title {i}",
                body,
                len(body),
                "{}",
                0,
                1,
                t_val,
                t_val,
                None,
            )
        )
    conn.executemany(
        """INSERT INTO raw_events
           (id, source, connector, source_id, kind, t_start, t_end, t_observed,
            actor, project, privacy_tier, title, body_text, body_char_len,
            event_json, deleted, revision, created_at, updated_at, valid_until)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        bulk_rows,
    )
    conn.commit()

    # 1. Verify EXPLAIN QUERY PLAN for ALL warehouse & browser-breakdown queries WITHOUT ANALYZE
    q1_plan = " ".join(
        str(r[3])
        for r in conn.execute(
            """EXPLAIN QUERY PLAN
               SELECT source, COUNT(*),
                      SUM(CASE WHEN privacy_tier != 'local_only' THEN 1 ELSE 0 END),
                      SUM(CASE WHEN privacy_tier = 'local_only' THEN 1 ELSE 0 END),
                      SUM(CASE WHEN privacy_tier != 'local_only'
                                AND valid_until IS NOT NULL AND valid_until <= ? THEN 1 ELSE 0 END),
                      SUM(CASE WHEN privacy_tier != 'local_only'
                                AND (valid_until IS NULL OR valid_until > ?)
                                AND (COALESCE(body_char_len, 0) >= 15
                                     OR (source = 'calendar.local' AND COALESCE(body_char_len, 0) >= 2))
                          THEN 1 ELSE 0 END),
                      SUM(COALESCE(body_char_len, 0))
               FROM raw_events
               WHERE deleted = 0
               GROUP BY source""",
            (now_ms, now_ms),
        ).fetchall()
    )
    assert "COVERING INDEX idx_raw_warehouse_stats" in q1_plan, q1_plan

    q2_plan = " ".join(
        str(r[3])
        for r in conn.execute(
            """EXPLAIN QUERY PLAN
               SELECT source, date(t_start / 1000, 'unixepoch', 'localtime') AS day_str, COUNT(*) AS cnt
               FROM raw_events
               WHERE deleted = 0 AND t_start >= ? AND t_start <= ?
               GROUP BY source, day_str""",
            (now_ms - 90 * day_ms, now_ms + day_ms),
        ).fetchall()
    )
    assert "SEARCH raw_events USING COVERING INDEX idx_raw_active_time_source" in q2_plan, q2_plan

    q2b_plan = " ".join(
        str(r[3])
        for r in conn.execute(
            """EXPLAIN QUERY PLAN
               SELECT source, strftime('%Y-%m-%d %H', t_start / 1000, 'unixepoch', 'localtime') AS hour_str, COUNT(*) AS cnt
               FROM raw_events
               WHERE deleted = 0 AND t_start >= ? AND t_start <= ?
               GROUP BY source, hour_str""",
            (now_ms - 7 * day_ms, now_ms),
        ).fetchall()
    )
    assert "SEARCH raw_events USING COVERING INDEX idx_raw_active_time_source" in q2b_plan, q2b_plan

    q_browser_plan = " ".join(
        str(r[3])
        for r in conn.execute(
            """EXPLAIN QUERY PLAN
               SELECT kind, connector, COUNT(*), MAX(t_start),
                      SUM(CASE WHEN kind IN ('page_visit', 'page_read', 'page_pin')
                                AND COALESCE(body_char_len, 0) >= 300 THEN 1 ELSE 0 END)
               FROM raw_events
               WHERE deleted = 0 AND source = 'browser'
               GROUP BY kind, connector"""
        ).fetchall()
    )
    assert "COVERING INDEX idx_raw_active_browser_breakdown_cov" in q_browser_plan, q_browser_plan
    conn.close()

    with TestClient(app) as client:
        # 2. Cold compute embeds channels_status by default and fixes distilled_memories count
        r_cold = client.get("/api/channels/warehouse-summary")
        assert r_cold.status_code == 200
        p_cold = r_cold.json()
        assert p_cold["total_events"] == 4001
        assert p_cold["distilled_memories"] == 1
        assert p_cold["cache_state"] == "fresh"
        assert p_cold["revalidating"] is False
        assert isinstance(p_cold.get("channels_status"), dict)
        assert isinstance(p_cold["channels_status"].get("channels"), list)

        # include_channels=false omits embedded channels_status while still hitting hot cache (<50ms)
        t0 = time.perf_counter()
        r_hot = client.get("/api/channels/warehouse-summary?include_channels=false")
        dt_hot_ms = (time.perf_counter() - t0) * 1000.0
        assert r_hot.status_code == 200
        p_hot = r_hot.json()
        assert p_hot["cache_state"] == "fresh"
        assert p_hot["revalidating"] is False
        assert "channels_status" not in p_hot
        assert dt_hot_ms < 50.0, f"Hot warehouse-summary took {dt_hot_ms:.2f}ms (expected <50ms)"

        # 3. Simulate background collector write -> SWR serves stale immediately (<50ms) and refreshes asynchronously
        conn_bg = sqlite3.connect(str(tmp_path / "hub.sqlite3"))
        conn_bg.execute(
            """INSERT INTO raw_events
               (id, source, connector, source_id, kind, t_start, t_end, t_observed,
                actor, project, privacy_tier, title, body_text, body_char_len,
                event_json, deleted, revision, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "ev_swr_live_1",
                "ai_chat",
                "ai_chat",
                "sid_swr_live_1",
                "note",
                now_ms,
                now_ms,
                now_ms,
                "user",
                "",
                "shareable",
                "SWR live write",
                "Substantive background event written while cache is warm.",
                56,
                "{}",
                0,
                1,
                now_ms,
                now_ms,
            ),
        )
        conn_bg.commit()
        conn_bg.close()

        t0 = time.perf_counter()
        r_swr = client.get("/api/channels/warehouse-summary")
        dt_swr_ms = (time.perf_counter() - t0) * 1000.0
        assert r_swr.status_code == 200
        p_swr = r_swr.json()
        assert p_swr["cache_state"] == "stale"
        assert p_swr["revalidating"] is True
        assert p_swr["total_events"] == 4001
        assert dt_swr_ms < 50.0, f"SWR stale warehouse-summary took {dt_swr_ms:.2f}ms (expected <50ms)"

        # Wait briefly for single-flight background refresh thread to publish the fresh snapshot
        deadline = time.monotonic() + 3.0
        p_after = p_swr
        while time.monotonic() < deadline:
            p_after = client.get("/api/channels/warehouse-summary").json()
            if p_after["cache_state"] == "fresh" and p_after["total_events"] == 4002:
                break
            time.sleep(0.05)
        assert p_after["cache_state"] == "fresh"
        assert p_after["revalidating"] is False
        assert p_after["total_events"] == 4002

        # 4. Explicit user config mutation hard-invalidates cache (even without ?refresh=true)
        r_toggle = client.post("/api/channels/builtin-modules", json={"source": "dev.github", "enabled": False})
        assert r_toggle.status_code == 200
        p_after_cfg = client.get("/api/channels/warehouse-summary").json()
        assert p_after_cfg["cache_state"] == "fresh"
        gh = next(s for s in p_after_cfg["sources"] if s["source"] == "dev.github")
        assert gh["enabled"] is False
        assert gh["health_state"] == "paused"

    # 5. Startup warmup hook populates cache asynchronously and shutdown joins cleanly with zero dangling threads
    app_warm = create_workbench_app(tmp_path, enable_plugin_scheduler=False)
    cv_router = app_warm.state.ch_vault_router
    try:
        cv_router.schedule_warehouse_warmup(delay_sec=0.0)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            with cv_router.warehouse_cache["lock"]:
                if cv_router.warehouse_cache["payload"] is not None:
                    break
            time.sleep(0.05)
        with cv_router.warehouse_cache["lock"]:
            assert cv_router.warehouse_cache["payload"] is not None
            assert cv_router.warehouse_cache["payload"]["total_events"] == 4002
    finally:
        cv_router.shutdown_background_tasks(timeout=2.0)
    with cv_router.warehouse_cache["lock"]:
        assert cv_router.warehouse_cache["bg_thread"] is None
        assert cv_router.warehouse_cache["warmup_thread"] is None


def test_rec290_h1_concurrent_refresh_and_hard_invalidation_race(tmp_path: Path, monkeypatch) -> None:
    """H1 regression: concurrent refresh=true must not clobber newer hard invalidations, and older SWR bg workers must not clobber refresh=true."""
    import threading

    import context_eval.workbench_channels_vault as wcv

    store = HubStore(tmp_path)
    now_ms = int(time.time() * 1000)
    store.ingest_event(
        _make_event(
            source="ai_chat",
            source_id="h1-init",
            text="Initial event for H1 concurrency race regression test.",
            t_start=now_ms - 60_000,
        )
    )
    app = create_workbench_app(tmp_path, enable_plugin_scheduler=False)
    orig_snap = wcv._warehouse_metrics_snapshot

    with TestClient(app) as client:
        # Warm cache
        p0 = client.get("/api/channels/warehouse-summary").json()
        assert p0["total_events"] == 1

        # Case A: refresh=true paused mid-compute while hard invalidation toggles dev.github -> False
        entered_refresh = threading.Event()
        release_refresh = threading.Event()
        pause_once = {"armed": True}

        def _hook_case_a(*args, **kwargs):
            res = orig_snap(*args, **kwargs)
            if pause_once["armed"]:
                pause_once["armed"] = False
                entered_refresh.set()
                release_refresh.wait(timeout=3.0)
            return res

        monkeypatch.setattr(wcv, "_warehouse_metrics_snapshot", _hook_case_a)
        holder: dict[str, object] = {}

        def _run_refresh() -> None:
            holder["resp"] = client.get("/api/channels/warehouse-summary?refresh=true").json()

        t_ref = threading.Thread(target=_run_refresh)
        t_ref.start()
        assert entered_refresh.wait(timeout=3.0)
        # Hard invalidation occurs while refresh=true is still computing with stale enabled=True
        r_mut = client.post("/api/channels/builtin-modules", json={"source": "dev.github", "enabled": False})
        assert r_mut.status_code == 200
        release_refresh.set()
        t_ref.join(timeout=3.0)

        # Next normal read MUST NOT see stale enabled=True cached by the older refresh=true
        p_next = client.get("/api/channels/warehouse-summary").json()
        gh_next = next(s for s in p_next["sources"] if s["source"] == "dev.github")
        assert gh_next["enabled"] is False
        assert gh_next["health_state"] == "paused"

        # Case B: older SWR bg worker paused while newer refresh=true bumps gen and commits fresh count
        entered_bg = threading.Event()
        release_bg = threading.Event()

        def _hook_case_b(*args, **kwargs):
            res = orig_snap(*args, **kwargs)
            if threading.current_thread().name == "warehouse-swr-refresh":
                entered_bg.set()
                release_bg.wait(timeout=3.0)
            return res

        monkeypatch.setattr(wcv, "_warehouse_metrics_snapshot", _hook_case_b)
        # Re-enable dev.github and reset cooldown so SWR kicks immediately
        assert client.post("/api/channels/builtin-modules", json={"source": "dev.github", "enabled": True}).status_code == 200
        assert client.get("/api/channels/warehouse-summary").json()["total_events"] == 1
        with app.state.ch_vault_router.warehouse_cache["lock"]:
            app.state.ch_vault_router.warehouse_cache["last_bg_at"] = 0.0

        # External write #1 -> triggers SWR bg worker (which snapshots total_events == 2 and pauses)
        conn1 = sqlite3.connect(str(tmp_path / "hub.sqlite3"))
        conn1.execute(
            """INSERT INTO raw_events
               (id, source, connector, source_id, kind, t_start, t_end, t_observed,
                actor, project, privacy_tier, title, body_text, body_char_len,
                event_json, deleted, revision, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("ev_h1_bg1", "ai_chat", "ai_chat", "h1-bg1", "note", now_ms, now_ms, now_ms,
             "user", "", "shareable", "bg1", "Substantive event one for SWR race guard.", 41,
             "{}", 0, 1, now_ms, now_ms),
        )
        conn1.commit()
        conn1.close()

        r_stale = client.get("/api/channels/warehouse-summary").json()
        assert r_stale["cache_state"] == "stale" and r_stale["revalidating"] is True
        assert entered_bg.wait(timeout=3.0)

        # External write #2 + foreground refresh=true -> bumps gen and commits total_events == 3
        conn2 = sqlite3.connect(str(tmp_path / "hub.sqlite3"))
        conn2.execute(
            """INSERT INTO raw_events
               (id, source, connector, source_id, kind, t_start, t_end, t_observed,
                actor, project, privacy_tier, title, body_text, body_char_len,
                event_json, deleted, revision, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("ev_h1_fg2", "ai_chat", "ai_chat", "h1-fg2", "note", now_ms, now_ms, now_ms,
             "user", "", "shareable", "fg2", "Substantive event two for refresh precedence.", 45,
             "{}", 0, 1, now_ms, now_ms),
        )
        conn2.commit()
        conn2.close()

        r_fg = client.get("/api/channels/warehouse-summary?refresh=true").json()
        assert r_fg["total_events"] == 3

        # Release older SWR bg worker (which computed total_events == 2); it MUST NOT clobber 3
        release_bg.set()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            with app.state.ch_vault_router.warehouse_cache["lock"]:
                if not app.state.ch_vault_router.warehouse_cache["refreshing"]:
                    break
            time.sleep(0.02)

        r_final = client.get("/api/channels/warehouse-summary").json()
        assert r_final["total_events"] == 3


def test_rec290_h2_browser_breakdown_cov_index_and_legacy_zero_len(tmp_path: Path) -> None:
    """H2 regression: superseded idx_raw_active_browser_breakdown is dropped and _browser_breakdown uses cov index including zero_len fallback."""
    import context_eval.workbench_channels_vault as wcv

    HubStore(tmp_path)
    # Simulate an existing DB that still has the old narrow prefix index
    conn = sqlite3.connect(str(tmp_path / "hub.sqlite3"))
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_raw_active_browser_breakdown "
        "ON raw_events(source, kind, connector, t_start) WHERE deleted = 0 AND source = 'browser'"
    )
    conn.commit()
    conn.close()

    # Initializing HubStore / Workbench drops the superseded narrow index and retains only _cov
    HubStore(tmp_path)
    create_workbench_app(tmp_path, enable_plugin_scheduler=False)

    now_ms = int(time.time() * 1000)
    conn = sqlite3.connect(str(tmp_path / "hub.sqlite3"))
    idx_names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
    assert "idx_raw_active_browser_breakdown_cov" in idx_names
    assert "idx_raw_active_browser_breakdown" not in idx_names

    # Seed 1 modern rich visit, 1 thin history visit, and 1 legacy row with body_char_len=0 & 450-char body_text
    conn.executemany(
        """INSERT INTO raw_events
           (id, source, connector, source_id, kind, t_start, t_end, t_observed,
            actor, project, privacy_tier, title, body_text, body_char_len,
            event_json, deleted, revision, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        [
            ("br_rich", "browser", "browser-mv3", "u1", "page_visit", now_ms - 3000, now_ms - 3000, now_ms - 3000,
             "user", "", "shareable", "Rich", "R" * 500, 500, "{}", 0, 1, now_ms - 3000, now_ms - 3000),
            ("br_thin", "browser", "browser-history", "u2", "page_visit", now_ms - 2000, now_ms - 2000, now_ms - 2000,
             "user", "", "shareable", "Thin", "short history url", 17, "{}", 0, 1, now_ms - 2000, now_ms - 2000),
            ("br_legacy_zero", "browser", "browser-mv3", "u3", "page_visit", now_ms - 1000, now_ms - 1000, now_ms - 1000,
             "user", "", "shareable", "Legacy", "L" * 450, 0, "{}", 0, 1, now_ms - 1000, now_ms - 1000),
        ],
    )
    conn.commit()
    fb_plan = " ".join(
        str(r[3])
        for r in conn.execute(
            """EXPLAIN QUERY PLAN
               SELECT COUNT(*), SUM(CASE WHEN kind = 'page_visit' THEN 1 ELSE 0 END)
               FROM raw_events
               WHERE deleted = 0 AND source = 'browser'
                 AND kind IN ('page_visit', 'page_read', 'page_pin')
                 AND COALESCE(body_char_len, 0) = 0
                 AND LENGTH(body_text) >= 300"""
        ).fetchall()
    )
    conn.close()
    assert "idx_raw_active_browser_breakdown_cov" in fb_plan, fb_plan

    bk = wcv._browser_breakdown(tmp_path / "hub.sqlite3")
    assert bk["body_captured_visits"] == 2
    assert bk["history_only_visits"] == 1
    assert bk["mv3_connected"] is True


def test_rec291_warehouse_chinese_alert_sanitization_and_neutrality(tmp_path: Path, monkeypatch) -> None:
    """REC-291: Sanitize raw English collector/debug logs into natural Chinese guidance while staying 100% platform-neutral."""
    from context_eval.workbench_channels_vault import _humanize_warehouse_alert

    # 1. Unit checks across raw English collector log patterns
    lbl_ic, msg_ic = _humanize_warehouse_alert(
        "voice",
        "同步异常",
        "Audio waiting for iCloud metadata (sensevoice-small): created=0, existing=0, skipped_errors=0, icloud_pending_download=12",
    )
    assert lbl_ic == "待下载"
    assert "iCloud" in msg_ic and "访达" in msg_ic and "12" in msg_ic
    for raw_frag in ("Audio waiting", "sensevoice-small", "created=0", "existing=0", "skipped_errors"):
        assert raw_frag not in msg_ic

    lbl_acc, msg_acc = _humanize_warehouse_alert("clipboard", "同步异常", "Accessibility permission missing")
    assert lbl_acc == "缺少系统权限"
    assert "辅助功能" in msg_acc and "Accessibility" not in msg_acc

    lbl_auth, msg_auth = _humanize_warehouse_alert("dev.github", "同步异常", "HTTP 401 unauthorized: token expired")
    assert lbl_auth == "需登录授权"
    assert "授权" in msg_auth and "401" not in msg_auth

    lbl_to, msg_to = _humanize_warehouse_alert("dev.github", "同步异常", "Request timed out after 30s")
    assert lbl_to == "同步超时"
    assert "超时" in msg_to and "timed out" not in msg_to

    lbl_lock, msg_lock = _humanize_warehouse_alert("browser", "同步异常", "sqlite3.OperationalError: database is locked")
    assert lbl_lock == "暂时繁忙"
    assert "繁忙" in msg_lock and "sqlite3" not in msg_lock

    lbl_tb, msg_tb = _humanize_warehouse_alert("browser", "同步异常", "Traceback (most recent call last): ValueError: bad row")
    assert "Traceback" not in msg_tb and "ValueError" not in msg_tb and "异常" in msg_tb

    # H3 regressions: normal sensevoice engine tag with runtime error MUST NOT trigger "转写待配置"
    lbl_sv_err, msg_sv_err = _humanize_warehouse_alert(
        "voice",
        "同步异常",
        "Audio synced (sensevoice-small): created=0, existing=2, skipped_errors=1",
    )
    assert lbl_sv_err == "同步异常"
    assert "转写组件" not in msg_sv_err and "sensevoice-small" not in msg_sv_err and "created=0" not in msg_sv_err

    # Timeout / sqlite-busy with voice engine tag MUST be classified as timeout / busy (not ASR missing)
    lbl_sv_to, msg_sv_to = _humanize_warehouse_alert(
        "voice",
        "同步异常",
        "Audio sync (sensevoice-small) timed out after 30s",
    )
    assert lbl_sv_to == "同步超时" and "超时" in msg_sv_to

    # Genuine missing/unready ASR cues DO classify as "转写待配置"
    lbl_asr_miss, msg_asr_miss = _humanize_warehouse_alert(
        "voice",
        "同步异常",
        "sensevoice-small model missing: download required",
    )
    assert lbl_asr_miss == "转写待配置" and "离线语音转写组件" in msg_asr_miss

    lbl_no_asr, msg_no_asr = _humanize_warehouse_alert(
        "voice",
        "同步异常",
        "Audio synced (existing-transcripts-only): created=0, existing=0, skipped_no_asr=3",
    )
    assert lbl_no_asr == "转写待配置" and "离线语音转写组件" in msg_no_asr

    # Word-boundary guard: "details" must NOT trigger "tls" network error; icloud_unverified=2 sanitized
    lbl_det, msg_det = _humanize_warehouse_alert("voice", "同步异常", "Details pending: icloud_unverified=2")
    assert lbl_det != "连接中断" and "icloud_unverified" not in msg_det

    # Already-natural Chinese guidance is preserved verbatim
    lbl_zh, msg_zh = _humanize_warehouse_alert("notes.obsidian", "同步异常", "本地知识库目录不存在，请重新选择路径")
    assert msg_zh == "本地知识库目录不存在，请重新选择路径"

    # 2. Use only the synthetic collector status below, independent of the developer's iCloud inventory.
    monkeypatch.setenv("CONTEXT_AUDIO_ICLOUD_DIR", str(tmp_path / "no-recordings"))
    HubStore(tmp_path)
    now_ms = int(time.time() * 1000)
    conn = sqlite3.connect(str(tmp_path / "hub.sqlite3"))
    conn.execute(
        "INSERT OR REPLACE INTO collector_status (collector, source, status, message, updated_at) VALUES (?, ?, ?, ?, ?)",
        (
            "audio",
            "voice",
            "degraded",
            "Audio waiting for iCloud metadata (sensevoice-small): created=0, existing=0, skipped_errors=0, icloud_pending_download=7",
            now_ms - 500,
        ),
    )
    conn.commit()
    conn.close()

    app = create_workbench_app(tmp_path, enable_plugin_scheduler=False)
    with TestClient(app) as client:
        payload = client.get("/api/channels/warehouse-summary?refresh=true").json()
    voice_row = next(s for s in payload["sources"] if s["source"] == "voice")
    assert voice_row["health_state"] == "warn"
    assert voice_row["health_label"] == "待下载"
    assert "访达" in voice_row["health_display_message"] and "7" in voice_row["health_display_message"]
    assert "created=0" not in voice_row["health_display_message"]
    assert "sensevoice-small" not in voice_row["health_display_message"]


def test_rec290_291_warehouse_skeleton_instant_paint_monochrome_and_ui_jsdom(tmp_path: Path) -> None:
    """REC-290 + REC-291 JSDOM & CSS verification: skeleton, zero duplicate /status call, instant paint, monochrome palette, control hierarchy, chevron affordance, integer books & Chinese alerts."""
    css_path = _REPO_ROOT / "packages" / "eval" / "src" / "context_eval" / "workbench_assets" / "workbench.css"
    css = css_path.read_text(encoding="utf-8")
    assert "--md-sys-color-skeleton-base:" in css
    assert "--md-sys-color-skeleton-highlight:" in css
    assert "@keyframes rm-sk-shimmer" in css
    assert ".wh-skeleton-card" in css or ".wh-sk-donut" in css
    assert "@media (prefers-reduced-motion: reduce)" in css
    rm_idx = css.rfind("@media (prefers-reduced-motion: reduce)")
    assert ".rm-sk" in css[rm_idx:] and "animation: none;" in css[rm_idx:]

    app = create_workbench_app(tmp_path, enable_plugin_scheduler=False)
    html = TestClient(app).get("/").text
    data_file = tmp_path / "payload_290_291.json"
    data_file.write_text(json.dumps({"html": html}), encoding="utf-8")

    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const data = JSON.parse(fs.readFileSync(process.argv[2], 'utf-8'));

const embeddedChannels = {
  channels: [
    { source: 'ai_chat', product_name: 'AI 对话', enabled: true, toggleable: true, is_plugin: false, builtin_official: true, collector_name: 'ai_chat', ui_views: ['ai_chat'], counts: { total: 80, shareable: 80, local_only: 0 } },
    { source: 'voice', product_name: '语音记录', enabled: true, toggleable: true, is_plugin: false, builtin_official: true, collector_name: 'audio', ui_views: ['raw_stream'], counts: { total: 12, shareable: 10, local_only: 2 } }
  ],
  builtin_modules: [],
  plugins: [],
  doctors: {},
  chat_allowlist: { allow_sessions: [], project_map: {} },
  im_sessions: []
};

const warehousePayload = {
  total_events: 120,
  effective_events: 90,
  effective_rate: 0.75,
  local_only_events: 20,
  total_chars: 106690000,
  effective_chars: 90000000,
  streak_days: 15,
  week_new_events: 34,
  distilled_memories: 22,
  cache_state: 'fresh',
  revalidating: false,
  channels_status: embeddedChannels,
  sources: [
    {
      source: 'ai_chat', product_name: 'AI 对话', icon: 'ai_chat',
      is_plugin: false, builtin_official: true, enabled: true, category: 'core', ui_views: ['ai_chat'],
      total: 80, effective: 76, effective_rate: 0.95, local_only: 0, expired: 0, filtered_short: 4,
      total_chars: 80000000, effective_chars: 75000000, health_state: 'live', health_label: '实时', health_message: '',
      active_days_30: 25, days_30: Array.from({length: 30}, (_, i) => ({date: `2026-12-${String(i+1).padStart(2,'0')}`, count: 2, level: 2})),
      im_summary: null
    },
    {
      source: 'voice', product_name: '语音记录', icon: 'voice',
      is_plugin: false, builtin_official: true, enabled: true, category: 'core', ui_views: ['raw_stream'],
      total: 40, effective: 14, effective_rate: 0.35, local_only: 20, expired: 0, filtered_short: 6,
      total_chars: 26690000, effective_chars: 15000000, health_state: 'warn', health_label: '待下载',
      health_message: 'Audio waiting for iCloud metadata (sensevoice-small): created=0, existing=0, skipped_errors=0, icloud_pending_download=9',
      health_display_message: '',
      active_days_30: 10, days_30: Array.from({length: 30}, (_, i) => ({date: `2026-12-${String(i+1).padStart(2,'0')}`, count: i < 28 ? 1 : 0, level: i < 28 ? 1 : 3})),
      im_summary: null
    }
  ]
};

let holdWarehouseResolve = null;
let holdNextWarehouse = false;
let failNextWarehouse = false;
let swrQueue = [];
const warehouseCalls = [];
const statusCallsAfterBoot = [];
let trackStatusCalls = false;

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
      if (u.includes('/api/channels/warehouse-summary')) {
        warehouseCalls.push(u);
        if (holdNextWarehouse) {
          holdNextWarehouse = false;
          await new Promise((resolve) => { holdWarehouseResolve = resolve; });
        }
        if (failNextWarehouse) {
          failNextWarehouse = false;
          return { ok: false, status: 500, json: async () => ({ detail: 'busy' }), text: async () => 'busy' };
        }
        const respObj = swrQueue.length ? swrQueue.shift() : warehousePayload;
        return { ok: true, status: 200, json: async () => respObj, text: async () => JSON.stringify(respObj) };
      }
      if (u.includes('/api/channels/status')) {
        if (trackStatusCalls) statusCallsAfterBoot.push(u);
        return { ok: true, status: 200, json: async () => embeddedChannels, text: async () => JSON.stringify(embeddedChannels) };
      }
      let body = { ok: true };
      if (u.includes('/api/timeline/memory')) body = { items: [], summary: {} };
      else if (u.includes('/api/memory/atlas')) body = { memories: [], decisions: [], summary: {}, user_profile: {}, project_profiles: {} };
      else if (u.includes('/api/plugins')) body = { ok: true, plugins: [], registries: [] };
      else if (u.includes('/api/agents/status')) body = { clients: [] };
      else if (u.includes('/api/vault/status')) body = { unlocked: false };
      else if (u.includes('/api/channels/chat/feeds')) body = { items: [] };
      return { ok: true, status: 200, json: async () => body, text: async () => JSON.stringify(body) };
    };
  }
});

function hexToMaxChannelSpread(hex) {
  const m = String(hex || '').trim().match(/^#([0-9a-f]{6})$/i);
  if (!m) return 999;
  const n = parseInt(m[1], 16);
  const r = (n >> 16) & 255, g = (n >> 8) & 255, b = n & 255;
  return Math.max(r, g, b) - Math.min(r, g, b);
}

(async () => {
  await new Promise((r) => setTimeout(r, 180));
  const w = dom.window;
  const doc = w.document;
  const st = w.eval('STATE');

  // 1. Cold load on #warehouse shows layout-faithful skeleton (NOT legacy plain text box) and NEVER calls /api/channels/status
  st.warehouse = null;
  st.channels = null;
  trackStatusCalls = true;
  holdNextWarehouse = true;
  w.switchTab('warehouse');

  const tabWh = doc.getElementById('tab-warehouse');
  const coldHasSkeletonCard = Boolean(tabWh.querySelector('.wh-skeleton-card'));
  const coldHasDonutSkeleton = Boolean(tabWh.querySelector('.wh-sk-donut'));
  const coldSkCount = tabWh.querySelectorAll('.rm-sk').length;
  const coldHasStageNote = Boolean(doc.getElementById('whSkStageNote'));
  const coldHasLegacyPlainBox = (tabWh.textContent || '').includes('正在聚合本机数据源');

  // Release cold fetch
  holdWarehouseResolve();
  await new Promise((r) => setTimeout(r, 40));

  const channelsHydratedFromSummary = Boolean(st.channels && Array.isArray(st.channels.channels) && st.channels.channels.length === 2);
  const duplicateStatusCalls = statusCallsAfterBoot.length;

  // 2. REC-291 Visual & Copy checks in Light mode
  const lightPetalFills = Array.from(doc.querySelectorAll('#whSunburstSvg .wh-petal')).map(el => el.getAttribute('fill'));
  const lightMaxSpread = Math.max(...lightPetalFills.map(hexToMaxChannelSpread));
  const actsScaleButtons = doc.querySelectorAll('#tab-warehouse .wh-acts [data-wh-action="set-scale"]').length;
  const actsButtonsText = Array.from(doc.querySelectorAll('#tab-warehouse .wh-acts button')).map(b => b.textContent.trim());
  const vizScaleButtons = doc.querySelectorAll('#tab-warehouse .wh-viz-col [data-wh-action="set-scale"]').length;
  const vizMetricCells = doc.querySelectorAll('#tab-warehouse .wh-viz-metrics .wh-vm-cell').length;
  const rowCount = doc.querySelectorAll('#tab-warehouse .wh-row').length;
  const chevCount = doc.querySelectorAll('#tab-warehouse .wh-row .wh-row-chev').length;
  const subText = doc.querySelector('#tab-warehouse .wh-sub')?.textContent || '';
  const warnText = doc.querySelector('#tab-warehouse .wh-warn-bar .wh-warn-txt')?.textContent || '';
  const warnBtnText = doc.querySelector('#tab-warehouse .wh-warn-bar button')?.textContent?.trim() || '';

  // Open voice config modal -> warning inside modal MUST also be sanitized Chinese
  w.openWarehouseConfig('voice');
  const modalWarnText = doc.querySelector('#whConfigModalBody .wh-warn-bar')?.textContent || '';
  w.closeWarehouseConfig();

  // 3. Dark theme monochrome palette check
  st.theme = 'dark';
  w.applyTheme();
  const darkPetalFills = Array.from(doc.querySelectorAll('#whSunburstSvg .wh-petal')).map(el => el.getAttribute('fill'));
  const darkMaxSpread = Math.max(...darkPetalFills.map(hexToMaxChannelSpread));
  const paletteChangedOnThemeSwitch = lightPetalFills[0] !== darkPetalFills[0];

  // 4. Instant paint on re-entering #warehouse while revalidation is in flight (NEVER flashes back to skeleton)
  w.switchTab('today');
  holdNextWarehouse = true;
  w.switchTab('warehouse');
  const instantHasHeroNotSkeleton = Boolean(tabWh.querySelector('.wh-hero-card')) && !tabWh.querySelector('.wh-skeleton-card');
  const instantHasRevalidatingBadge = Boolean(tabWh.querySelector('.wh-revalidating-badge'));
  holdWarehouseResolve();
  await new Promise((r) => setTimeout(r, 40));
  const badgeClearedAfterReval = !tabWh.querySelector('.wh-revalidating-badge');

  // 5. Hovering Ring 2B (filtered/isolated arc) toggles .is-ok OFF on #whOrbS; leaving restores .is-ok ON
  const petalsAll = Array.from(doc.querySelectorAll('#whSunburstSvg .wh-petal'));
  const fltPetal = petalsAll.find(p => Number(p.getAttribute('fill-opacity')) <= 0.25);
  fltPetal.dispatchEvent(new w.MouseEvent('mouseover', { bubbles: true }));
  const orbIsOkOnFilteredHover = doc.getElementById('whOrbS').classList.contains('is-ok');
  doc.querySelector('#tab-warehouse .wh-hero-card').dispatchEvent(new w.MouseEvent('mouseover', { bubbles: true }));
  const orbIsOkAfterLeave = doc.getElementById('whOrbS').classList.contains('is-ok');

  // 6. Client-side H3 alert sanitizer regressions
  const jsSenseVoiceRuntimeErr = w._whHumanizeAlert({
    source: 'voice',
    health_message: 'Audio synced (sensevoice-small): created=0, existing=2, skipped_errors=1',
  });
  const jsExceptionColon = w._whHumanizeAlert({
    source: 'browser',
    health_message: 'Exception: unexpected lock',
  });
  const jsDetailsNotTls = w._whHumanizeAlert({
    source: 'voice',
    health_message: 'Details pending: icloud_unverified=2',
  });

  // 7. Cold error -> retry button recovery
  st.warehouse = null;
  st.channels = null;
  failNextWarehouse = true;
  await w.loadWarehouse(false);
  const errCardShown = Boolean(tabWh.querySelector('.wh-err-card'));
  const retryBtn = tabWh.querySelector('[data-wh-action="retry"]');
  retryBtn.click();
  await new Promise((r) => setTimeout(r, 50));
  const recoveredAfterRetry = Boolean(tabWh.querySelector('.wh-hero-card')) && !tabWh.querySelector('.wh-err-card');

  // 8. Multi-step bounded SWR follow-up updates both STATE.warehouse and STATE.channels via include_channels=true
  const updatedChannels = {
    ...embeddedChannels,
    channels: [
      ...embeddedChannels.channels,
      { source: 'clipboard', product_name: '剪贴板', enabled: true, toggleable: true, is_plugin: false, builtin_official: true, collector_name: 'clipcontext', ui_views: ['raw_stream'], counts: { total: 5, shareable: 5, local_only: 0 } }
    ]
  };
  swrQueue = [
    { ...warehousePayload, total_events: 120, revalidating: true, cache_state: 'stale' },
    { ...warehousePayload, total_events: 120, revalidating: true, cache_state: 'stale' },
    { ...warehousePayload, total_events: 125, revalidating: false, cache_state: 'fresh', channels_status: updatedChannels },
  ];
  const callsBeforeSwr = warehouseCalls.length;
  await w.loadWarehouse(false);
  await new Promise((r) => setTimeout(r, 2100));
  const swrFinalTotal = st.warehouse.total_events;
  const swrFinalChannelsLen = (st.channels && st.channels.channels) ? st.channels.channels.length : 0;
  const swrFollowUpUrls = warehouseCalls.slice(callsBeforeSwr);

  console.log(JSON.stringify({
    errs: w.__errs,
    coldHasSkeletonCard,
    coldHasDonutSkeleton,
    coldSkCount,
    coldHasStageNote,
    coldHasLegacyPlainBox,
    channelsHydratedFromSummary,
    duplicateStatusCalls,
    warehouseCallCount: warehouseCalls.length,
    lightMaxSpread,
    darkMaxSpread,
    paletteChangedOnThemeSwitch,
    actsScaleButtons,
    actsButtonsText,
    vizScaleButtons,
    vizMetricCells,
    rowCount,
    chevCount,
    subText,
    warnText,
    warnBtnText,
    modalWarnText,
    instantHasHeroNotSkeleton,
    instantHasRevalidatingBadge,
    badgeClearedAfterReval,
    orbIsOkOnFilteredHover,
    orbIsOkAfterLeave,
    jsSenseVoiceRuntimeErr,
    jsExceptionColon,
    jsDetailsNotTls,
    errCardShown,
    recoveredAfterRetry,
    swrFinalTotal,
    swrFinalChannelsLen,
    swrFollowUpUrls,
  }));
  process.exit(0);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    script_file = tmp_path / "run_wh_290_291.js"
    script_file.write_text(script, encoding="utf-8")
    env = dict(os.environ)
    env["NODE_PATH"] = str(_find_jsdom_node_modules())
    proc = subprocess.run(
        ["node", str(script_file), str(data_file)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    out = json.loads(proc.stdout.strip().splitlines()[-1])

    assert out["errs"] == [], f"JSDOM errors: {out['errs']}"
    assert out["coldHasSkeletonCard"] is True
    assert out["coldHasDonutSkeleton"] is True
    assert out["coldSkCount"] >= 20
    assert out["coldHasStageNote"] is True
    assert out["coldHasLegacyPlainBox"] is False
    assert out["channelsHydratedFromSummary"] is True
    assert out["duplicateStatusCalls"] == 0, f"Expected 0 redundant /api/channels/status calls, got {out['duplicateStatusCalls']}"
    assert out["warehouseCallCount"] >= 5

    # Restrained monochrome cool-neutral palette in both Light and Dark themes (no saturated rainbow/red/amber/green petals)
    assert out["lightMaxSpread"] <= 28, f"Light palette too saturated: max RGB spread={out['lightMaxSpread']}"
    assert out["darkMaxSpread"] <= 28, f"Dark palette too saturated: max RGB spread={out['darkMaxSpread']}"
    assert out["paletteChangedOnThemeSwitch"] is True

    # Control hierarchy: scale toggle relocated under Sunburst legend; global bar strictly global actions
    assert out["actsScaleButtons"] == 0
    assert out["actsButtonsText"] == ["采集健康", "导入聊天记录", "连接数据源", "全部同步"]
    assert out["vizScaleButtons"] == 2
    assert out["vizMetricCells"] == 4

    # Row click affordance chevron
    assert out["rowCount"] == 2
    assert out["chevCount"] == 2

    # Clean integer book conversion (no 1066.9 decimal)
    assert "1,067 本书" in out["subText"]
    assert ".9 本书" not in out["subText"]

    # Chinese alert sanitization in both banner and config modal (zero raw English logs)
    assert "iCloud" in out["warnText"] and "访达" in out["warnText"] and "9" in out["warnText"]
    assert out["warnBtnText"] == "查看处理 →"
    for bad in ("Audio waiting", "sensevoice-small", "created=0", "existing=0"):
        assert bad not in out["warnText"]
        assert bad not in out["modalWarnText"]
    assert "访达" in out["modalWarnText"]

    # Instant paint & subtle revalidating badge on tab switch back
    assert out["instantHasHeroNotSkeleton"] is True
    assert out["instantHasRevalidatingBadge"] is True
    assert out["badgeClearedAfterReval"] is True

    # Ring 2B filtered arc hover removes .is-ok green accent; leaving restores .is-ok
    assert out["orbIsOkOnFilteredHover"] is False
    assert out["orbIsOkAfterLeave"] is True

    # Client-side H3 sanitizer parity
    assert "转写组件" not in out["jsSenseVoiceRuntimeErr"] and "created=0" not in out["jsSenseVoiceRuntimeErr"]
    assert "Exception:" not in out["jsExceptionColon"] and "异常" in out["jsExceptionColon"]
    assert "网络连接中断" not in out["jsDetailsNotTls"] and "icloud_unverified" not in out["jsDetailsNotTls"]

    # Cold error -> retry recovery
    assert out["errCardShown"] is True
    assert out["recoveredAfterRetry"] is True

    # Multi-step bounded SWR follow-up updates both STATE.warehouse & STATE.channels via include_channels=true
    assert out["swrFinalTotal"] == 125
    assert out["swrFinalChannelsLen"] == 3
    assert len(out["swrFollowUpUrls"]) == 3
    assert all("include_channels=true" in u for u in out["swrFollowUpUrls"])



def test_browser_config_only_updates_edited_fields_and_rejects_stale_writers(tmp_path: Path) -> None:
    from context_collectors.browser import save_browser_config

    path = tmp_path / "browser_config.json"
    save_browser_config(path, {
        "disabled_browsers": ["demo"], "sync_search_queries": False,
        "enrich_timeout_s": 8.5, "enrich_batch_timeout_s": 19,
        "blocked_domains": ["a.example"], "min_dwell_ms": 12000,
    })
    path.write_text(json.dumps({**json.loads(path.read_text()), "future_option": True}))
    client = TestClient(create_workbench_app(tmp_path, enable_plugin_scheduler=False))
    endpoint = "/api/channels/browser/config"
    rev = client.get(endpoint).json()["revision"]
    posted = client.post(endpoint, json={"revision": rev, "blocked_domains": ["*.b.example"]})
    assert posted.status_code == 200
    assert posted.json()["revision"] != rev
    assert client.post(endpoint, json={"revision": rev, "blocked_domains": []}).status_code == 409
    for rule in ("https://b.example/", "a,b", "", "a b", "*."):
        assert client.post(endpoint, json={"blocked_domains": [rule]}).status_code == 422
    data = json.loads(path.read_text())
    assert data["blocked_domains"] == ["*.b.example"]
    assert data["disabled_browsers"] == ["demo"] and not data["sync_search_queries"]
    assert data["min_dwell_ms"] == 12000 and data["future_option"]
    assert data["enrich_timeout_s"] == 8.5 and data["enrich_batch_timeout_s"] == 19
    assert "future_option" not in posted.json()["config"]
    path.write_text("{bad")
    assert client.post(endpoint, json={"sync_bookmarks": True}).status_code == 503
    assert path.read_text() == "{bad"
    assert list(tmp_path.glob("browser_config.json.corrupt-*"))


def test_browser_contact_expires_and_does_not_require_vault(tmp_path: Path, monkeypatch) -> None:
    from context_eval import workbench_channels_vault as channels

    tick = time.time_ns() // 1_000_000
    client = TestClient(create_workbench_app(tmp_path, enable_plugin_scheduler=False))
    url = "/api/v2/health?client=browser-mv3"
    config = "/api/channels/browser/config"
    headers = {"Origin": "chrome-extension://" + "a" * 32}
    monkeypatch.setattr(channels, "now_ms", lambda: tick)
    client.get(url)
    client.get("/api/v2/health", headers=headers)
    assert not client.get(config).json()["recent_contact"]
    assert client.get(url, headers=headers).json() == {"status": "ok"}
    assert client.get(config).json()["recent_contact"]
    tick += 181_000
    status = client.get(config).json()
    assert not status["recent_contact"] and status["last_contact_ms"] == tick - 181_000
    assert not status["breakdown"]["mv3_seen"]
    signal = {"X-RawMemory-Client": "browser-mv3"}
    client.get(url, headers={**signal, "Origin": "http://127.0.0.1:8765"})
    assert not client.get(config).json()["recent_contact"]
    client.get(url, headers=signal)
    assert client.get(config).json()["recent_contact"]


def test_browser_warehouse_controls_jsdom(tmp_path: Path) -> None:
    app = create_workbench_app(tmp_path, enable_plugin_scheduler=False)
    html = tmp_path / "workbench.html"
    html.write_text(TestClient(app).get("/").text)
    script = tmp_path / "browser.cjs"
    script.write_text(r"""
const assert = require("node:assert/strict");
const {JSDOM} = require("jsdom");
const html = require("node:fs").readFileSync(process.argv[2], "utf8");
let posts = [], recent = false, fail = false, corrupt = false;
let revision = "v1", mode = "", reads = 0, release;
const config = {
  blocked_domains: ["a.example"], local_only_domains: ["b.example"], sync_bookmarks: true,
  sync_search_queries: false, disabled_browsers: ["demo"], min_dwell_ms: 0
};
const channels = {channels: [], doctors: {browser: {profiles: [
  {browser:"Test", profile:"One", readable:true},
  {browser:"Test", profile:"<img src=x>", readable:false, error:"Operation not permitted"}
]}}};
const dom = new JSDOM(html, {
  url: "http://127.0.0.1:8765/#warehouse", runScripts:"dangerously", pretendToBeVisual:true,
  beforeParse(w) {
    w.matchMedia = () => ({ matches:false, addEventListener(){}, removeEventListener(){} });
    w.fetch = async (url, opts={}) => {
      let data = url.includes("/api/channels") ? channels : {};
      if (url.includes("/api/channels/warehouse")) data = {sources:[]};
      if (url === "/api/channels/browser/config") {
        if (opts.method === "POST") {
          posts.push(JSON.parse(opts.body));
          if (fail) return {ok:false, json:async()=>({detail:"配置冲突"})};
          if (mode === "conflict") return {ok:false,status:409,json:async()=>({})};
        } else {
          reads++;
          if (mode === "wait") await new Promise(resolve=>{release=resolve});
        }
        if (mode === "html") return {ok:true,json:async()=>{throw new SyntaxError("PRIVATE_MARKER")}};
        data = {config: {...config, config_error:corrupt}, revision, breakdown:{mv3_seen:true},
          recent_contact:recent, last_contact_ms:recent ? Date.now() : 0, desktop_version:"0.5.0b11", ext_dist_path:recent ? null : '/demo/<img src=x>'};
        if (mode === "malformed") data.config.blocked_domains = "not an array";
      }
      return {ok:true, json:async()=>data, text:async()=>""};
    };
  }
});
const w = dom.window, doc=w.document;
const wait = () => new Promise(res=>setTimeout(res,35));
const el = id => doc.getElementById("whBr" + id);
const click = name => doc.querySelector('[data-wh-cfg-action="browser-' + name + '"]').click();
const key = (key, shiftKey=false) => doc.activeElement.dispatchEvent(
  new w.KeyboardEvent("keydown",{key,shiftKey,bubbles:true,cancelable:true}));
const modal = doc.getElementById("whConfigModal");
const close = modal.querySelector('[data-wh-cfg-action="close"]');
let prompts = 0, discard = false;
w.confirm = () => { prompts++; return discard; };
(async () => {
  await wait();
  w.eval("STATE").channels = channels;
  const area = doc.getElementById("tab-warehouse");
  w._bindWarehouseEvents(area);
  area.innerHTML = '<div data-sid="browser" role="button" tabindex="0">Browser</div>';
  area.firstElementChild.focus();
  key("Enter");
  await wait();
  assert.equal(doc.activeElement,close);
  key("Tab",true);
  assert.equal(doc.activeElement.dataset.perm,"fullDiskAccess");
  key("Tab");
  assert.equal(doc.activeElement,close);
  el("SyncBm").click();
  el("SyncBm").click();
  area.innerHTML = area.innerHTML; // a background refresh replaced the opener
  key("Escape");
  assert.equal(prompts,0);
  assert(modal.classList.contains("hidden"));
  assert.equal(doc.activeElement,area.firstElementChild);
  key(" ");
  await wait();
  assert.match(el("Status").textContent, /近 3 分钟未联络，曾检测到扩展/);
  const body = doc.getElementById("whBrowser");
  assert.match(body.textContent, /1 \/ 2 可读/);
  assert.equal(body.querySelector(".wh-br-profiles").open,false);
  assert.equal(body.querySelector(".wh-br-reload").hidden,true);
  assert(body.querySelector('[data-perm="fullDiskAccess"]'));
  assert(body.querySelector('[data-target="browser_ext"]'));
  assert.equal(body.querySelector("img"), null);
  assert.equal(el("MinDwell").value, "0");
  assert.equal(el("Blocked").value, "a.example, b.example");
  assert.equal(el("LocalOnly"), null);
  assert(el("SyncBm").checked && !el("SyncSearch").checked);
  const setup = el("Setup");
  setup.open = true;
  const copy = setup.querySelector('[data-wh-cfg-action="browser-copy-page"]');
  copy.focus();
  Object.defineProperty(w.navigator, "clipboard", {value: {writeText: async () => {throw Error("denied");}}});
  doc.execCommand = cmd => cmd === "copy";
  copy.click();
  await wait();
  assert.equal(doc.querySelector("body > textarea[readonly]"), null);
  assert(doc.activeElement === copy, "fallback copy lost keyboard focus");
  setup.open = false;
  const initialSync = doc.querySelector('#whConfigModalBody [data-wh-cfg-action="sync-one"]');
  initialSync.focus();
  w._renderWarehouseConfigModal();
  assert(doc.activeElement === initialSync && initialSync.isConnected, "stable refresh replaced focused sync");

  el("Blocked").value = "a.example，b.example，c.example";
  el("SyncBm").click();
  el("SyncSearch").click();
  recent = true;
  click("check");
  w._renderWarehouseConfigModal();
  await wait();
  assert.match(el("Status").textContent, /已连入/);
  const link = el("Dist").querySelector("a");
  assert.equal(link.href,"https://github.com/rawmemory/raw-memory/releases/download/v0.5.0-beta.11/read-for-agent-mv3-v0.5.0.zip");
  assert(link.rel.includes("noopener"));
  assert(!w._browserDesktopDownload('"><img src=x>').includes("<img"));
  assert(!w._browserDesktopDownload("0.5.0dev").includes("/download/"));
  assert.equal(el("Blocked").value, "a.example，b.example，c.example");
  const sync = () => doc.querySelector('#whConfigModalBody [data-wh-cfg-action="sync-one"]');
  assert(sync().disabled);
  el("MinDwell").value = "-1";
  click("save");
  assert.equal(posts.length,0);
  el("MinDwell").value = "100";
  fail = true;
  click("save");
  await wait();
  assert.match(el("Result").textContent,/冲突/);
  fail = false;
  click("save");
  click("save");
  await wait();
  assert.equal(posts.length,2);
  assert.deepEqual(posts[1],{
    revision:"v1",blocked_domains:["a.example","b.example","c.example"],local_only_domains:[],
    min_dwell_ms:100,sync_bookmarks:false,sync_search_queries:true
  });
  assert.match(el("Result").textContent,/已保存/);
  assert(!sync().disabled);
  assert.equal(w.dispatchEvent(new w.Event("beforeunload",{cancelable:true})),true);
  key("Tab");
  assert(modal.contains(doc.activeElement));
  mode = "wait";
  body.querySelector(".wh-br-check").focus();
  click("check");
  close.focus();
  const count = reads;
  click("check");
  click("save");
  assert.equal(reads,count);
  assert.equal(posts.length,2);
  mode = "";
  revision = "v2";
  config.blocked_domains = ["updated.example"];
  config.local_only_domains = [];
  release();
  await wait();
  assert.equal(doc.activeElement,close);
  assert.equal(el("Blocked").value,"updated.example");
  el("Blocked").value = "draft.example";
  el("Blocked").dispatchEvent(new w.Event("input",{bubbles:true}));
  assert.match(el("Result").textContent,/尚未保存/);
  assert.equal(w.dispatchEvent(new w.Event("beforeunload",{cancelable:true})),false);
  el("Blocked").focus();
  key("Escape");
  close.click();
  modal.click();
  w.openWarehouseConfig("calendar.local");
  w.switchTab("today");
  assert.equal(prompts,5);
  assert.equal(w.eval("STATE.tab"),"warehouse");
  assert.equal(w.eval("STATE.warehouseConfigSource"),"browser");
  assert.equal(el("Blocked").value,"draft.example");
  assert(!modal.classList.contains("hidden"));
  mode = "conflict";
  body.querySelector('[data-wh-cfg-action="browser-save"]').focus();
  click("save");
  // jsdom does not blur a disabled fieldset the way Chromium does.
  close.focus();
  close.blur();
  click("check");
  assert.equal(reads,count);
  await wait();
  assert.equal(posts.at(-1).revision,"v2");
  assert.match(el("Result").textContent,/冲突/);
  assert(el("Blocked").readOnly && !el("Blocked").matches(":disabled"));
  assert.equal(body.querySelector(".wh-br-reload").hidden,false);
  assert.equal(doc.activeElement,body.querySelector(".wh-br-reload"));
  revision = "v3";
  config.blocked_domains = ["other.example"];
  click("check");
  await wait();
  assert.equal(el("Blocked").value,"draft.example");
  click("save");
  assert.equal(posts.length,3);
  mode = "html";
  const readsBeforeDiscard = reads;
  click("reload");
  assert.equal(reads,readsBeforeDiscard);
  assert.equal(prompts,6);
  discard = true;
  click("reload");
  await wait();
  assert.match(el("Status").textContent,/检测失败/);
  assert.equal(el("Blocked").value,"draft.example");
  assert.doesNotMatch(body.textContent,/PRIVATE_MARKER/);
  mode = "";
  body.querySelector(".wh-br-reload").focus();
  click("reload");
  await wait();
  assert.equal(doc.activeElement,body.querySelector(".wh-br-check"));
  assert.equal(el("Blocked").value,"other.example");
  assert.equal(body.querySelector(".wh-br-reload").hidden,true);
  el("Blocked").value = "EXAMPLE.test，example.test";
  el("Blocked").dispatchEvent(new w.Event("input",{bubbles:true}));
  mode = "html";
  click("save");
  await wait();
  assert.deepEqual(posts.at(-1).blocked_domains,["example.test"]);
  assert.equal(posts.at(-1).revision,"v3");
  assert.match(el("Result").textContent,/重新检测/);
  assert.doesNotMatch(body.textContent,/PRIVATE_MARKER/);
  mode = "malformed";
  click("check");
  await wait();
  assert.match(el("Result").textContent,/完整隐私配置/);
  assert.equal(el("Blocked").value,"EXAMPLE.test，example.test");
  mode = "";
  corrupt = true;
  click("check");
  await wait();
  assert.match(el("Result").textContent,/暂停/);
  click("save");
  assert.equal(posts.length,4);
  w.closeWarehouseConfig();
  assert.equal(doc.activeElement,area.firstElementChild);
  assert(!doc.getElementById("whBrowser"));
  corrupt = true;
  w.openWarehouseConfig("browser");
  await wait();
  assert.match(el("Policy").textContent,/暂停/);
  assert(!el("Blocked"));
  assert(sync().disabled);
  w.close();
  process.exit(0);
})().catch(e=>{console.error(e);process.exit(1);});
""")
    proc = subprocess.run(
        ["node", str(script), str(html)], env={**os.environ, "NODE_PATH": str(_find_jsdom_node_modules())},
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert proc.returncode == 0, proc.stderr
