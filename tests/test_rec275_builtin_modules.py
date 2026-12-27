"""Comprehensive tests for REC-275: Built-in Official Core Modules vs External `.rmplugin` Community Isolation."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import shutil
import subprocess
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from context_collectors.registry import (
    BUILTIN_CORE_SOURCES,
    BUILTIN_OFFICIAL_MODULE_SOURCES,
    get_builtin_module_specs,
    list_channel_specs,
)
from context_eval.plugin_manager import (
    PluginManager,
    builtin_modules_config_path,
    is_builtin_module_enabled,
)
from context_eval.workbench import _render_workbench_html, create_workbench_app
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
            candidates.append((_REPO_ROOT / common).resolve().parent / "extensions" / "browser" / "node_modules")
    except Exception:
        pass
    for cand in candidates:
        if (cand / "jsdom").exists():
            return cand
    raise RuntimeError(f"jsdom not found in {candidates}")


def _run_jsdom(tmp_path: Path, name: str, script: str) -> dict[str, Any]:
    node_bin = shutil.which("node")
    assert node_bin, "node is required for JSDOM tests"
    nm = _find_jsdom_node_modules()
    payload_path = tmp_path / f"{name}_payload.json"
    payload_path.write_text(
        json.dumps({"html": _render_workbench_html(modular=False)}),
        encoding="utf-8",
    )
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin:/opt/homebrew/bin", "NODE_PATH": str(nm)}
    proc = subprocess.run(
        [node_bin, "-e", script, str(payload_path)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert proc.returncode == 0, f"JSDOM failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    return json.loads(lines[-1])


def _make_rmplugin_zip(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, content in files.items():
            zf.writestr(rel, content.encode("utf-8"))
    return buf.getvalue()


def test_rec275_registry_promotes_official_modules_and_preserves_neutrality() -> None:
    """Verify calendar.local, notes.obsidian, and dev.github are promoted to tier='builtin' official modules cleanly."""
    specs = {s["source"]: s for s in list_channel_specs()}
    builtin_specs = {s["source"]: s for s in get_builtin_module_specs()}

    expected_official = {"calendar.local", "notes.obsidian", "dev.github"}
    builtin_keys = set(builtin_specs.keys())
    assert set(BUILTIN_OFFICIAL_MODULE_SOURCES) == expected_official
    assert builtin_keys >= set(BUILTIN_CORE_SOURCES)
    assert builtin_keys >= set(BUILTIN_OFFICIAL_MODULE_SOURCES)

    for src in ("calendar.local", "notes.obsidian", "dev.github"):
        sp = specs[src]
        assert sp["category"] == "builtin_official"
        assert sp["tier"] == "builtin"
        assert sp["toggleable"] is True
        assert sp["default_enabled"] is True

    assert specs["notes.obsidian"]["unified_into"] == "knowledge"
    assert specs["calendar.local"]["consumption_mode"] == "live_state"
    assert specs["dev.github"]["consumption_mode"] == "hybrid"
    assert specs["vault"]["toggleable"] is False


def test_rec275_atomic_toggle_api_fail_closed_corrupt_and_sync_gating(tmp_path: Path) -> None:
    """Verify atomic toggle persistence, fail-closed corrupt backup, sidebar/status omission, and 403 sync block when OFF."""
    hub_dir = tmp_path / "hub_builtins"
    HubStore(hub_dir)
    client = TestClient(create_workbench_app(hub_dir))

    # Static GET /api/channels/builtin-modules works cleanly (not shadowed by parameterized routes)
    r_list = client.get("/api/channels/builtin-modules")
    assert r_list.status_code == 200
    body = r_list.json()
    assert body["ok"] is True
    assert body["config_corrupt"] is False
    mods_by_src = {m["source"]: m for m in body["builtin_modules"]}
    assert {"calendar.local", "notes.obsidian", "dev.github", "browser", "ai_chat"} <= set(mods_by_src.keys())
    assert mods_by_src["dev.github"]["enabled"] is True

    # Toggle dev.github OFF -> persisted atomically, omitted from active /api/channels/status, and /api/channels/sync returns 403
    r_off = client.post("/api/channels/builtin-modules", json={"source": "dev.github", "enabled": False})
    assert r_off.status_code == 200
    assert r_off.json()["module"]["enabled"] is False
    cfg_file = builtin_modules_config_path(hub_dir)
    assert cfg_file.is_file()
    persisted = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert persisted["modules"]["dev.github"]["enabled"] is False

    st_off = client.get("/api/channels/status").json()
    active_sources_off = {c["source"] for c in st_off["channels"]}
    assert "dev.github" not in active_sources_off
    assert "calendar.local" in active_sources_off

    r_sync_off = client.post("/api/channels/sync", json={"collector": "github"})
    assert r_sync_off.status_code == 403

    # Toggle dev.github back ON -> restored in /api/channels/status & sync succeeds cleanly
    r_on = client.post("/api/channels/builtin-modules", json={"source": "dev.github", "enabled": True})
    assert r_on.status_code == 200
    assert r_on.json()["module"]["enabled"] is True
    st_on = client.get("/api/channels/status").json()
    assert "dev.github" in {c["source"] for c in st_on["channels"]}
    r_sync_on = client.post("/api/channels/sync", json={"collector": "github"})
    assert r_sync_on.status_code == 200
    assert r_sync_on.json()["report"]["status"] == "ok"

    # Non-toggleable core module `vault` cannot be disabled
    assert client.post("/api/channels/builtin-modules", json={"source": "vault", "enabled": False}).status_code == 400

    # Corrupt builtin_modules_config.json MUST fail closed & create *.corrupt-* backup without clobbering original
    cfg_file.write_text("{corrupt json!!!", encoding="utf-8")
    r_corrupt = client.get("/api/channels/builtin-modules")
    assert r_corrupt.status_code == 200
    c_body = r_corrupt.json()
    assert c_body["config_corrupt"] is True
    c_mods = {m["source"]: m for m in c_body["builtin_modules"]}
    assert c_mods["dev.github"]["enabled"] is False
    assert c_mods["calendar.local"]["enabled"] is False
    assert c_mods["notes.obsidian"]["enabled"] is False
    assert is_builtin_module_enabled(hub_dir, "dev.github") is False
    corrupt_backups = list(hub_dir.glob("builtin_modules_config.json.corrupt-*"))
    assert len(corrupt_backups) >= 1


def test_rec275_legacy_plugin_reconciliation_zero_polling_when_off_and_community_rmplugin_intact(
    tmp_path: Path,
) -> None:
    """Verify legacy external plugin reconciliation, zero background sync when OFF, and intact community `.rmplugin` isolation."""
    hub_dir = tmp_path / "hub_reconcile"
    HubStore(hub_dir)
    client = TestClient(create_workbench_app(hub_dir))

    # 1. Install an older external `.rmplugin` for `calendar.local` (backward compatibility test)
    marker_file = tmp_path / "sync_ran.txt"
    cal_dir = tmp_path / "legacy-cal-plugin"
    (cal_dir / "scripts").mkdir(parents=True)
    (cal_dir / "scripts" / "sync.py").write_text(
        f"from pathlib import Path\nPath({str(marker_file)!r}).write_text('ran', encoding='utf-8')\nprint('{{\"status\": \"ok\", \"created\": 0}}')\n",
        encoding="utf-8",
    )
    (cal_dir / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "id": "legacy-calendar-connector",
                "name": "Legacy Calendar Connector",
                "version": "0.9.0",
                "source_namespace": "calendar.local",
                "default_privacy": "shareable",
                "consumption_mode": "live_state",
                "actions": [
                    {"id": "sync", "label": "Sync", "command": ["python3", "{plugin_dir}/scripts/sync.py"], "args": []}
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    r_inst = client.post("/api/plugins/install/url", json={"url": str(cal_dir)})
    assert r_inst.status_code == 200
    assert r_inst.json()["plugin"]["builtin_promoted"] is True
    assert r_inst.json()["plugin"]["tier"] == "builtin_legacy_plugin"

    # Reconciled cleanly to 1 entry in /api/channels/status (no duplicate slot!)
    st = client.get("/api/channels/status").json()
    cal_entries = [c for c in st["channels"] if c["source"] == "calendar.local"]
    assert len(cal_entries) == 1
    assert cal_entries[0]["tier"] == "builtin"
    assert cal_entries[0]["builtin_official"] is True
    assert cal_entries[0]["legacy_plugin_reconciled"] is True

    # 2. Toggle built-in `calendar.local` OFF -> stops/disables legacy plugin AND guarantees zero background sync overhead
    r_off = client.post("/api/channels/builtin-modules", json={"source": "calendar.local", "enabled": False})
    assert r_off.status_code == 200
    assert "legacy-calendar-connector" in r_off.json()["reconciled_legacy_plugins"]

    # Even if plugin state is forced enabled on disk, PluginManager scheduler & run_action MUST skip/block it cleanly
    pm = PluginManager(hub_dir)
    pm.set_enabled("legacy-calendar-connector", True)
    sched_res = pm.run_scheduled_sync_cycle(force=True, include_auto_start_daemons=True)
    assert sched_res["ran_count"] == 0
    assert any(
        s["plugin_id"] == "legacy-calendar-connector" and s["reason"] == "builtin_module_disabled"
        for s in sched_res["skipped_plugins"]
    )
    assert not marker_file.exists(), "Disabled built-in module must never spawn sync subprocesses"
    with pytest.raises(PermissionError):
        pm.run_action("legacy-calendar-connector", "sync")

    # 3. External community `.rmplugin` ecosystem remains 100% intact (Zip-Slip block, SHA-256 check, local_only isolation)
    bad_zip = _make_rmplugin_zip({"../escape.txt": "boom"})
    r_slip = client.post(
        "/api/plugins/install/upload",
        json={"filename": "evil.rmplugin", "content_b64": base64.b64encode(bad_zip).decode("ascii")},
    )
    assert r_slip.status_code == 400

    comm_manifest = json.dumps(
        {
            "schema_version": 2,
            "id": "community-rss-isolated",
            "name": "Community RSS Reader",
            "version": "1.2.0",
            "author": "Open Community",
            "disclaimer": "Independent community connector.",
            "source_namespace": "feeds.community_rss",
            "icon": "rss",
            "default_privacy": "local_only",
            "ui_views": ["raw_stream"],
        }
    )
    good_zip = _make_rmplugin_zip({"manifest.json": comm_manifest})
    good_sha = hashlib.sha256(good_zip).hexdigest()

    # Wrong SHA-256 rejected
    r_bad_sha = client.post(
        "/api/plugins/install/upload",
        json={
            "filename": "rss.rmplugin",
            "content_b64": base64.b64encode(good_zip).decode("ascii"),
            "expected_sha256": "0" * 64,
        },
    )
    assert r_bad_sha.status_code == 400

    # Valid SHA-256 succeeds and stays fail-closed local_only in community tier
    r_good = client.post(
        "/api/plugins/install/upload",
        json={
            "filename": "rss.rmplugin",
            "content_b64": base64.b64encode(good_zip).decode("ascii"),
            "expected_sha256": good_sha,
        },
    )
    assert r_good.status_code == 200
    comm_pl = r_good.json()["plugin"]
    assert comm_pl["tier"] == "community"
    assert comm_pl["builtin_promoted"] is False
    assert comm_pl["default_privacy"] == "local_only"
    assert comm_pl["sha256_verified"] is True


def test_rec275_plugins_ui_builtin_vs_community_separation_and_toggle_jsdom(tmp_path: Path) -> None:
    """Verify clean UI separation between built-in official modules (zero plugin clutter) and community `.rmplugin` cards."""
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf-8'));

const togglePosts = [];
let builtinModules = [
  { source: 'browser', product_name: 'Read for Agent', category: 'active', tier: 'builtin', builtin_official: false, toggleable: true, enabled: true, default_privacy: 'shareable', effective_privacy: 'shareable', counts: { total: 10 }, collector_name: 'browser' },
  { source: 'calendar.local', product_name: 'Apple 日历与提醒事项', category: 'builtin_official', tier: 'builtin', builtin_official: true, toggleable: true, enabled: true, default_privacy: 'shareable', effective_privacy: 'shareable', counts: { total: 4 }, collector_name: 'calendar', icon: 'calendar' },
  { source: 'notes.obsidian', product_name: 'Obsidian / 本地 Markdown 知识库', category: 'builtin_official', tier: 'builtin', builtin_official: true, toggleable: true, enabled: true, unified_into: 'knowledge', default_privacy: 'shareable', effective_privacy: 'shareable', counts: { total: 12 }, collector_name: 'obsidian', icon: 'doc' },
  { source: 'dev.github', product_name: 'GitHub 开发活动', category: 'builtin_official', tier: 'builtin', builtin_official: true, toggleable: true, enabled: true, unified_into: 'connectors', ui_views: ['status_only'], default_privacy: 'shareable', effective_privacy: 'shareable', counts: { total: 6 }, collector_name: 'github', icon: 'code' },
];

const communityPlugins = [
  {
    id: 'legacy-cal-old',
    name: 'Legacy Cal Plugin',
    version: '0.8.0',
    author: 'Community',
    source_namespace: 'calendar.local',
    tier: 'builtin_legacy_plugin',
    builtin_promoted: true,
    enabled: true,
    default_privacy: 'shareable',
    effective_privacy: 'shareable',
    counts: { total: 4 },
  },
  {
    id: 'community-rss-isolated',
    name: 'Community RSS Reader',
    version: '1.2.0',
    author: 'Open Community',
    description: 'External isolated RSS connector',
    disclaimer: 'Independent community plugin',
    source_namespace: 'feeds.community_rss',
    tier: 'community',
    builtin_promoted: false,
    icon: 'rss',
    enabled: true,
    default_privacy: 'local_only',
    effective_privacy: 'local_only',
    counts: { total: 9 },
  },
];

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#plugins',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.__errs = [];
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.fetch = async (url, init) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u === '/api/channels/builtin-modules' && init && init.method === 'POST') {
        const body = JSON.parse(init.body || '{}');
        togglePosts.push(body);
        builtinModules = builtinModules.map((m) => (m.source === body.source ? { ...m, enabled: Boolean(body.enabled) } : m));
        return ok({ ok: true, module: builtinModules.find((m) => m.source === body.source), builtin_modules: builtinModules });
      }
      if (u.startsWith('/api/channels/status')) {
        return ok({
          channels: [
            ...builtinModules.filter((m) => m.enabled).map((m) => ({ ...m, is_plugin: false })),
            { source: 'feeds.community_rss', product_name: 'Community RSS Reader', is_plugin: true, plugin_id: 'community-rss-isolated', icon: 'rss', counts: { total: 9 } },
          ],
          builtin_modules: builtinModules,
          plugins: communityPlugins,
          doctors: {},
        });
      }
      if (u.startsWith('/api/plugins')) {
        return ok({
          builtin_modules: builtinModules,
          plugins: communityPlugins,
          broken_plugins: [],
          registries: [],
          suggested_registries: [],
        });
      }
      if (u.startsWith('/api/onboarding/status')) {
        return ok({ should_show: false, completed: true, step: 2, summary: {}, clients: [] });
      }
      return ok({ items: [], total: 0, stats: {} });
    };
  },
});

(async () => {
  await new Promise((r) => setTimeout(r, 150));
  const w = dom.window;
  const doc = w.document;

  const builtinSec = doc.querySelector('#tab-plugins [data-pl-section="builtin"]');
  const commSec = doc.querySelector('#tab-plugins [data-pl-section="community"]');
  const builtinTitle = builtinSec ? builtinSec.querySelector('.pl-section-title')?.textContent?.trim() : '';
  const commTitle = commSec ? commSec.querySelector('.pl-section-title')?.textContent?.trim() : '';

  const builtinSources = Array.from(builtinSec.querySelectorAll('.market-card')).map((c) => c.dataset.connectorSource);
  const commSources = Array.from(commSec.querySelectorAll('.market-card')).map((c) => c.dataset.connectorSource);
  const builtinCardsText = Array.from(builtinSec.querySelectorAll('.market-card')).map((c) => c.textContent || '').join('\n');
  const builtinBtnLabels = Array.from(builtinSec.querySelectorAll('button')).map((b) => (b.textContent || '').trim());

  // Built-in official cards MUST have zero install / upgrade / daemon / uninstall clutter
  const builtinHasZeroPluginClutter = !(
    builtinCardsText.includes('一键安装')
    || builtinCardsText.includes('升级 ↑')
    || builtinCardsText.includes('启动进程')
    || builtinCardsText.includes('停止进程')
    || builtinCardsText.includes('卸载')
    || builtinBtnLabels.some((lbl) => /安装|升级|进程|卸载/.test(lbl))
  );
  // Obsidian built-in card points directly to Knowledge tab
  const obsKnowledgeCta = Boolean(builtinSec.querySelector('[data-connector-source="notes.obsidian"] [data-pl-action="open-knowledge"]'));
  // Community section keeps its isolated toggle controls & deduplicates promoted legacy calendar plugin
  const commHasToggle = Boolean(commSec.querySelector('[data-pl-action="toggle-enabled"][data-plugin-id="community-rss-isolated"]'));
  const commHasPrivacyToggle = Boolean(commSec.querySelector('[data-pl-action="toggle-privacy"][data-plugin-id="community-rss-isolated"]'));

  // Context Warehouse consolidates all channels into a single sidebar entry (zero per-channel clutter in left rail).
  const sidebarBefore = Array.from(doc.querySelectorAll('#sidebarNav [data-tab="channels"]')).map((b) => b.dataset.channel);
  const hasWarehouseNav = Boolean(doc.querySelector('#sidebarNav [data-tab="warehouse"]'));

  // Toggle dev.github built-in module OFF via one-click switch
  const ghSwitch = builtinSec.querySelector('[data-pl-action="toggle-builtin"][data-source="dev.github"]');
  ghSwitch.click();
  await new Promise((r) => setTimeout(r, 120));

  const sidebarAfter = Array.from(doc.querySelectorAll('#sidebarNav [data-tab="channels"]')).map((b) => b.dataset.channel);
  const ghOffText = doc.querySelector('#tab-plugins [data-connector-source="dev.github"]')?.textContent || '';

  console.log(JSON.stringify({
    errs: w.__errs,
    builtinTitle,
    builtinBadge: builtinSec.querySelector('.origin-badge.first-party')?.textContent?.trim(),
    commTitle,
    builtinSources,
    commSources,
    builtinHasZeroPluginClutter,
    obsKnowledgeCta,
    commHasToggle,
    commHasPrivacyToggle,
    hasWarehouseNav,
    sidebarBefore,
    sidebarAfter,
    togglePosts,
    ghOffShowsZeroOverhead: ghOffText.includes('已关闭'),
  }));
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    res = _run_jsdom(tmp_path, "rec275_builtins_ui", script)
    assert res["errs"] == []
    assert res["builtinTitle"] == "内置模块"
    assert res["builtinBadge"] == "官方"
    assert "社区连接器" in res["commTitle"]
    assert ".rmplugin" in res["commTitle"]
    assert {"browser", "calendar.local", "notes.obsidian", "dev.github"} <= set(res["builtinSources"])
    assert res["commSources"] == ["feeds.community_rss"]
    assert res["builtinHasZeroPluginClutter"] is True
    assert res["obsKnowledgeCta"] is True
    assert res["commHasToggle"] is True
    assert res["commHasPrivacyToggle"] is False
    assert res["hasWarehouseNav"] is True
    assert res["sidebarBefore"] == []
    assert res["sidebarAfter"] == []
    assert res["togglePosts"] == [{"source": "dev.github", "enabled": False}]
    assert res["ghOffShowsZeroOverhead"] is True


def test_rec275_legacy_plugin_off_on_recovery_and_watch_collectors_enforcement(tmp_path: Path) -> None:
    """Verify legacy plugin OFF->ON recovery without lockout AND watch_collectors/run_collector disabled-module skip."""
    from context_collectors.registry import set_builtin_module_config
    from context_collectors.runtime import (
        DirectHubSink,
        HubCheckpointStore,
        SyncReport,
        run_collector,
        watch_collectors,
    )

    hub_dir = tmp_path / "hub_off_on"
    store = HubStore(hub_dir)
    client = TestClient(create_workbench_app(hub_dir))

    # 1. Legacy plugin OFF -> ON recovery without locking out plugins_state.json
    gh_dir = tmp_path / "legacy-gh-plugin"
    (gh_dir / "scripts").mkdir(parents=True)
    (gh_dir / "scripts" / "sync.py").write_text(
        'print(\'{"status": "ok", "created": 0, "notes": ["synced"]}\')\n',
        encoding="utf-8",
    )
    (gh_dir / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "id": "legacy-github-connector",
                "name": "Legacy GitHub Connector",
                "version": "1.0.0",
                "source_namespace": "dev.github",
                "default_privacy": "shareable",
                "consumption_mode": "hybrid",
                "actions": [
                    {"id": "sync", "label": "Sync GitHub", "command": ["python3", "{plugin_dir}/scripts/sync.py"], "args": []}
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    assert client.post("/api/plugins/install/url", json={"url": str(gh_dir)}).status_code == 200

    # Toggle built-in dev.github OFF -> hidden from status & run_action blocked, but plugins_state enabled preserved
    assert client.post("/api/channels/builtin-modules", json={"source": "dev.github", "enabled": False}).status_code == 200
    assert "dev.github" not in {c["source"] for c in client.get("/api/channels/status").json()["channels"]}
    pm = PluginManager(hub_dir)
    assert pm.get_plugin("legacy-github-connector")["enabled"] is True

    # Toggle built-in dev.github back ON -> legacy plugin recovers immediately & exposes legacy_sync_action_id
    r_on = client.post("/api/channels/builtin-modules", json={"source": "dev.github", "enabled": True})
    assert r_on.status_code == 200
    assert r_on.json()["module"]["legacy_sync_action_id"] == "sync"
    gh_ch = [c for c in client.get("/api/channels/status").json()["channels"] if c["source"] == "dev.github"]
    assert len(gh_ch) == 1
    assert gh_ch[0]["legacy_plugin_reconciled"] is True
    assert gh_ch[0]["plugin_id"] == "legacy-github-connector"
    act_res = pm.run_action("legacy-github-connector", "sync")
    assert act_res["ok"] is True

    # 2. Enforce builtin_modules_config.json inside run_collector & watch_collectors (zero sync() call when OFF!)
    class _StubWindowCollector:
        name = "window"
        source = "window"

        def __init__(self) -> None:
            self.sync_calls = 0

        def doctor(self) -> dict[str, Any]:
            return {"available": True}

        def sync(self, sink: Any, checkpoints: Any) -> SyncReport:
            self.sync_calls += 1
            return SyncReport(collector=self.name, source=self.source, status="ok")

    col = _StubWindowCollector()
    sink = DirectHubSink(store)
    cps = HubCheckpointStore(store)

    set_builtin_module_config(hub_dir, "window", enabled=False)
    rep_direct = run_collector(col, sink, cps, data_dir=hub_dir)
    assert rep_direct.status == "skipped"
    assert rep_direct.message == "builtin_module_disabled"
    assert col.sync_calls == 0

    ticks_off = watch_collectors([col], sink, cps, max_ticks=1, data_dir=hub_dir)
    assert len(ticks_off) == 1
    assert ticks_off[0][0].status == "skipped"
    assert ticks_off[0][0].message == "builtin_module_disabled"
    assert col.sync_calls == 0

    # Re-enable -> watch_collectors invokes sync() cleanly
    set_builtin_module_config(hub_dir, "window", enabled=True)
    ticks_on = watch_collectors([col], sink, cps, max_ticks=1, data_dir=hub_dir)
    assert ticks_on[0][0].status == "ok"
    assert col.sync_calls == 1


def test_rec275_detail_view_sync_dispatch_for_native_calendar_and_legacy_plugin_jsdom(tmp_path: Path) -> None:
    """Verify official detail view routes calendar.local to native EventKit bridge and reconciled legacy plugins to plugin-action."""
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf-8'));

const builtinModules = [
  {
    source: 'calendar.local',
    product_name: 'Apple 日历与提醒事项',
    category: 'builtin_official',
    tier: 'builtin',
    builtin_official: true,
    toggleable: true,
    enabled: true,
    default_privacy: 'shareable',
    effective_privacy: 'shareable',
    counts: { total: 2 },
    collector_name: 'calendar',
    icon: 'calendar',
  },
  {
    source: 'dev.github',
    product_name: 'GitHub 开发活动',
    category: 'builtin_official',
    tier: 'builtin',
    builtin_official: true,
    toggleable: true,
    enabled: true,
    reconciled_legacy_plugin: true,
    legacy_plugin_id: 'legacy-github-connector',
    legacy_sync_action_id: 'sync',
    legacy_sync_action_label: 'Sync GitHub',
    default_privacy: 'shareable',
    effective_privacy: 'shareable',
    counts: { total: 5 },
    collector_name: 'github',
    icon: 'code',
  },
];

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#plugins',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.__errs = [];
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.webkit = { messageHandlers: { nativeAction: { postMessage() {} } } };
    win.fetch = async (url) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/channels/status')) return ok({ channels: [], builtin_modules: builtinModules, plugins: [], doctors: {} });
      if (u.startsWith('/api/plugins')) return ok({ builtin_modules: builtinModules, plugins: [], broken_plugins: [], registries: [], suggested_registries: [] });
      if (u.startsWith('/api/onboarding/status')) return ok({ should_show: false, completed: true, step: 2, summary: {}, clients: [] });
      return ok({ items: [], total: 0, stats: {} });
    };
  },
});

(async () => {
  await new Promise((r) => setTimeout(r, 150));
  const w = dom.window;
  const doc = w.document;

  // 1. Open calendar.local detail view -> sync button uses native bridge action
  doc.querySelector('#tab-plugins [data-pl-action="select-detail"][data-plugin-id="official:calendar.local"]').click();
  await new Promise((r) => setTimeout(r, 30));
  const hasNativeCalSync = Boolean(doc.querySelector('#tab-plugins [data-pl-action="sync-cal-native"]'));

  // 2. Open dev.github detail view -> sync button routes to reconciled legacy plugin's real plugin-action
  doc.querySelector('#tab-plugins [data-pl-action="close-detail"]').click();
  await new Promise((r) => setTimeout(r, 20));
  doc.querySelector('#tab-plugins [data-pl-action="select-detail"][data-plugin-id="official:dev.github"]').click();
  await new Promise((r) => setTimeout(r, 30));
  const legacySyncBtn = doc.querySelector('#tab-plugins [data-action="plugin-action"][data-plugin-id="legacy-github-connector"][data-action-id="sync"]');

  console.log(JSON.stringify({
    errs: w.__errs,
    hasNativeCalSync,
    hasLegacyPluginSyncDispatch: Boolean(legacySyncBtn),
  }));
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    res = _run_jsdom(tmp_path, "rec275_detail_sync", script)
    assert res["errs"] == []
    assert res["hasNativeCalSync"] is True
    assert res["hasLegacyPluginSyncDispatch"] is True


@pytest.mark.parametrize("malformed", [
    {"modules": {"browser": {"enabled": "false"}}},
    {"modules": {"ai_chat": {"enabled": 0}}},
    {"modules": {"ai_chat": {"privacy_tier": "not-a-tier"}}},
    {"modules": {"window": None}}, {"modules": []}, {"module": {}},
])
def test_invalid_module_policy_never_enables_capture_or_resets_other_choices(tmp_path, malformed):
    from context_collectors.registry import set_builtin_module_config

    path = builtin_modules_config_path(tmp_path)
    original = json.dumps(malformed)
    path.write_text(original)
    path.chmod(0o644)
    assert not is_builtin_module_enabled(tmp_path, "browser")
    assert not is_builtin_module_enabled(tmp_path, "ai_chat")
    with pytest.raises(ValueError):
        set_builtin_module_config(tmp_path, "window", enabled=True)
    assert path.read_text() == original
    copies = list(tmp_path.glob("*.corrupt-*"))
    assert len(copies) == 1
    assert copies[0].stat().st_mode & 0o777 == 0o600


def test_linked_or_non_regular_module_config_is_not_a_missing_file(tmp_path):
    path = builtin_modules_config_path(tmp_path)
    path.mkdir()
    assert not is_builtin_module_enabled(tmp_path, "browser")
    path.rmdir()
    path.symlink_to(tmp_path / "missing.json")
    assert not is_builtin_module_enabled(tmp_path, "browser")
