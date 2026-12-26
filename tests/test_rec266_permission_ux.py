"""Tests for REC-266: Unified Just-in-Time macOS System Permission Primer & Native Permissions Center."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from context_eval.workbench import _render_workbench_html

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
    for c in candidates:
        if (c / "jsdom").exists():
            return c
    raise RuntimeError(f"jsdom not found in {candidates}")


def _run_jsdom_script(tmp_path: Path, name: str, script: str) -> dict:
    node_bin = shutil.which("node")
    assert node_bin, "node is required for Workbench JSDOM tests"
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
    assert proc.returncode == 0, f"JSDOM script failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    return json.loads(lines[-1])


def test_rec266_native_swift_permission_center_contracts_and_zero_jargon() -> None:
    """Verify Swift native bridge supports all 5 permissions + relaunch, and PermissionsWindowView contains zero developer jargon."""
    app_dir = _REPO_ROOT / "native" / "RawMemoryApp" / "Sources" / "RawMemoryApp"
    pm_src = (app_dir / "PermissionsManager.swift").read_text(encoding="utf-8")
    state_src = (app_dir / "AppState.swift").read_text(encoding="utf-8")
    web_src = (app_dir / "WorkbenchWebView.swift").read_text(encoding="utf-8")
    mb_src = (app_dir / "MenuBarView.swift").read_text(encoding="utf-8")

    # 1. PermissionsManager safe helpers, PID-wait relaunch with --open-workbench, & cached signingStatus
    assert "func openScreenRecordingSettings()" in pm_src
    assert "func openAccessibilitySettings()" in pm_src
    assert "func canScheduleBundleRelaunch()" in pm_src
    assert "func isKnownPermissionKey(" in pm_src
    assert "func scheduleBundleRelaunch(" in pm_src
    assert "private static let cachedSigningStatus" in pm_src
    assert 'while /bin/kill -0 "$pid"' in pm_src
    assert '[ "$remaining" -gt 0 ] || exit 1' in pm_src
    assert '"/usr/bin/open", "-n", bundlePath, "--args", "--open-workbench"' in pm_src
    assert 'exec "$@"' in pm_src

    # 2. Stage the relaunch first. The app delegate cleans up on actual termination.
    assert "func refreshPermissionsAsync()" in state_src
    assert "permissionCheckSeq" in state_src
    assert "appliedPermissionSeq" in state_src
    assert "func requestPermission(" in state_src
    assert "func relaunchSelfForPermissions()" in state_src
    assert "guard !isShuttingDown, PermissionsManager.canScheduleBundleRelaunch()" in state_src
    relaunch = state_src.split("func relaunchSelfForPermissions()", 1)[1].split("func setPrivacyPause(", 1)[0]
    assert relaunch.index("guard let helper = PermissionsManager.scheduleBundleRelaunch()") < relaunch.index("NSApp.terminate")
    assert "shutdown()" not in relaunch
    assert "permissionRelaunch?.isRunning" in relaunch
    delegate = (app_dir / "App.swift").read_text(encoding="utf-8")
    assert "func applicationWillTerminate" in delegate and "appState.shutdown()" in delegate
    assert "func nativeStatusPayloadFresh()" in state_src
    for field in ('"accessibility":', '"fullDiskAccess":', '"screenRecording":', '"calendar":', '"reminders":'):
        assert field in state_src

    # 3. WorkbenchWebView bridge handles all new permission actions & rejects unknown keys/panes
    assert 'case "requestPermission":' in web_src
    assert 'case "relaunchApp":' in web_src
    assert 'case "screenRecording":' in web_src
    bridge = web_src.split('case "relaunchApp":', 1)[1].split('case "openPermissionsWindow":', 1)[0]
    assert "let scheduled = state.relaunchSelfForPermissions()" in bridge
    assert '"ok": scheduled' in bridge
    assert '"unknown_permission_key"' in web_src
    assert '"unknown_pane"' in web_src
    assert "nativeStatusPayloadFresh()" in web_src

    # 4. PermissionsWindowView shows all 5 permissions, bounded polling, relaunch error, scroll container, and zero jargon
    win_start = mb_src.index("struct PermissionsWindowView: View")
    win_src = mb_src[win_start:]
    for label in ("日历（只读同步）", "提醒事项（只读同步）", "辅助功能", "完全磁盘访问", "屏幕录制（按需）"):
        assert label in win_src
    for label in ("完全访问", "只读取未完成的提醒", "手动连接的本机助手", "服务商可能收到检索片段"):
        assert label in win_src
    assert "默认仅留本机" not in win_src and "不上传云端" not in win_src
    assert ".task(id: waitingKey)" in win_src
    assert "guard waitingKey == wait" in win_src
    assert "relaunchError" in win_src
    assert "ScrollView" in win_src
    assert "relaunchSelfForPermissions()" in win_src
    for jargon in ("EventKit", "calendar.local", "ad-hoc", "make app-install", "app.rawmemory.desktop"):
        assert jargon not in win_src, f"Developer jargon `{jargon}` leaked into PermissionsWindowView"


def test_rec266_permission_primer_native_and_browser_flows_jsdom(tmp_path: Path) -> None:
    """Exercise Just-in-Time Primer across native calendar sync, live polling, restart CTA, plugin permission_denied, onboarding Escape isolation, and web fallback."""
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const data = JSON.parse(fs.readFileSync(process.argv[1], 'utf-8'));

async function runNativeScenario() {
  const nativeCalls = [];
  let perms = {
    calendar: false,
    calendarState: 'not_determined',
    reminders: false,
    remindersState: 'not_determined',
    accessibility: false,
    fullDiskAccess: false,
    screenRecording: false,
  };
  let axGrantAfterPolls = 999;
  let statusPolls = 0;

  const dom = new JSDOM(data.html, {
    url: 'http://127.0.0.1:8765/#channels/calendar.local',
    runScripts: 'dangerously',
    pretendToBeVisual: true,
    beforeParse(win) {
      win.__errs = [];
      win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
      win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
      win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
      win.cancelAnimationFrame = (id) => clearTimeout(id);
      win.webkit = {
        messageHandlers: {
          nativeAction: {
            postMessage(msg) {
              nativeCalls.push(msg);
              setTimeout(() => {
                if (msg.action === 'getStatus') {
                  statusPolls += 1;
                  if (statusPolls >= axGrantAfterPolls) perms.accessibility = true;
                  win.__onNativeActionResult({
                    requestId: msg.requestId,
                    ok: true,
                    nativeHost: true,
                    permissions: { ...perms },
                  });
                } else if (msg.action === 'requestPermission') {
                  if (msg.key === 'calendars') {
                    perms.calendar = true;
                    perms.calendarState = 'authorized';
                  }
                  win.__onNativeActionResult({
                    requestId: msg.requestId,
                    ok: true,
                    key: msg.key,
                    permissions: { ...perms },
                  });
                } else if (msg.action === 'syncCalendar') {
                  win.__onNativeActionResult({
                    requestId: msg.requestId,
                    ok: true,
                    created: 3,
                    note: '同步完成 · 新增 3 条',
                    permissions: { ...perms },
                  });
                } else if (msg.action === 'relaunchApp') {
                  win.__onNativeActionResult({ requestId: msg.requestId, ok: true });
                } else {
                  win.__onNativeActionResult({ requestId: msg.requestId, ok: true });
                }
              }, 5);
            },
          },
        },
      };
      win.fetch = async (url, init) => {
        const u = String(url);
        const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
        if (u.includes('/api/plugins/demo-screen/action/sync')) {
          return ok({ ok: false, status: 'permission_denied', notes: ['缺少屏幕录制权限，请先授权'] });
        }
        if (u.startsWith('/api/channels/status')) {
          return ok({
            channels: [
              { source: 'calendar.local', plugin_id: 'cal-local', name: '日历', config: {}, counts: { total: 0 } },
              { source: 'window', name: '窗口焦点', counts: { total: 2 } },
            ],
            doctors: {},
          });
        }
        if (u.startsWith('/api/plugins')) {
          return ok({ plugins: [{ id: 'demo-screen', name: '桌面连接器', source_namespace: 'screen.demo' }] });
        }
        if (u.startsWith('/api/onboarding/status')) {
          return ok({ should_show: false, completed: true, step: 2, summary: {}, clients: [] });
        }
        return ok({ items: [], total: 0, stats: {} });
      };
    },
  });

  await new Promise((r) => setTimeout(r, 120));
  const w = dom.window;
  const doc = w.document;

  // 1. Triggering calendar sync before calendar permission opens Pre-permission Primer
  const calRes = await w.eval(`syncCalendarViaNativeEventKit('cal-local', true, false)`);
  await new Promise((r) => setTimeout(r, 30));
  const modal = doc.getElementById('permissionPrimerModal');
  const primerOpenedBeforeCalSync = !modal.classList.contains('hidden');
  const calBtnBefore = modal.querySelector('[data-perm-action="request-now"]')?.textContent?.trim();
  const calExplanation = modal.textContent;

  // 2. Click "立即授权" -> grants calendar permission -> switches to success banner + continue CTA
  modal.querySelector('[data-perm-action="request-now"]').click();
  await new Promise((r) => setTimeout(r, 40));
  const calGrantedState = modal.querySelector('.perm-wrap')?.getAttribute('data-perm-granted');
  const continueBtn = modal.querySelector('[data-perm-action="continue-action"]');
  const continueText = continueBtn ? continueBtn.textContent.trim() : '';
  continueBtn.click();
  await new Promise((r) => setTimeout(r, 40));
  const calSyncCalledAfterGrant = nativeCalls.some((c) => c.action === 'syncCalendar');
  const modalClosedAfterContinue = modal.classList.contains('hidden');

  // 3. Accessibility waiting + live refresh flip -> auto-detects granted on focus/recheck
  axGrantAfterPolls = statusPolls + 2;
  w.eval(`openPermissionPrimer('accessibility')`);
  await new Promise((r) => setTimeout(r, 30));
  modal.querySelector('[data-perm-action="request-now"]').click();
  await new Promise((r) => setTimeout(r, 30));
  const axWaitingVisible = Boolean(modal.querySelector('.perm-wait-bar'));
  w.dispatchEvent(new w.Event('focus'));
  await new Promise((r) => setTimeout(r, 40));
  const axAutoGranted = modal.querySelector('.perm-wrap')?.getAttribute('data-perm-granted') === '1';

  // 4. Full Disk Access shows restart-required badge & relaunch CTA calling relaunchApp
  w.eval(`openPermissionPrimer('fullDiskAccess')`);
  await new Promise((r) => setTimeout(r, 25));
  const fdaHasRelaunchBtn = Boolean(modal.querySelector('[data-perm-action="relaunch-app"]'));
  modal.querySelector('[data-perm-action="relaunch-app"]').click();
  await new Promise((r) => setTimeout(r, 30));
  const relaunchCalled = nativeCalls.some((c) => c.action === 'relaunchApp');

  // 5. Plugin permission_denied automatically infers screenRecording & opens Primer
  await w.eval(`runPluginAction('demo-screen', 'sync', '同步')`);
  await new Promise((r) => setTimeout(r, 40));
  const pluginPrimerKey = modal.querySelector('.perm-wrap')?.getAttribute('data-perm-key');
  const pluginPrimerOpen = !modal.classList.contains('hidden');

  // 6. Overview mode shows all 5 permissions with zero developer jargon
  modal.querySelector('[data-perm-action="show-overview"]').click();
  await new Promise((r) => setTimeout(r, 20));
  const overviewCount = modal.querySelectorAll('.perm-overview-row').length;
  const overviewText = modal.textContent || '';

  // 7. Escape closes permissionPrimerModal WITHOUT closing onboardingOverlay underneath
  await w.eval(`(async () => {
    ONBOARDING_STATE.open = true;
    const ob = document.getElementById('onboardingOverlay');
    if (ob) ob.classList.remove('hidden');
    _bindOnboardingEvents();
  })()`);
  doc.dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
  await new Promise((r) => setTimeout(r, 20));
  const primerClosedByEsc = modal.classList.contains('hidden');
  const onboardingStayedOpen = w.eval(`ONBOARDING_STATE.open === true`);

  // 8. Opening already-granted calendar permission MUST NOT toast "已开启" and MUST provide "在系统设置中管理" button
  const toasts = [];
  const origShowToast = w.eval(`showToast`);
  w.eval(`window.__origToast = showToast; showToast = (m) => { window.__toasts.push(String(m)); window.__origToast(m); };`);
  w.__toasts = toasts;
  w.eval(`openPermissionPrimer('calendars')`);
  await new Promise((r) => setTimeout(r, 40));
  const grantedManageBtn = modal.querySelector('[data-perm-action="open-settings"]');
  const alreadyGrantedHasManageBtn = Boolean(grantedManageBtn);
  const spuriousToastOnAlreadyGranted = toasts.some((t) => t.includes('已开启「日历」权限'));
  if (grantedManageBtn) grantedManageBtn.click();
  await new Promise((r) => setTimeout(r, 20));
  const openSettingsCalledFromGranted = nativeCalls.some((c) => c.action === 'openSystemSettings' && c.pane === 'calendars');
  w.eval(`closePermissionPrimer()`);

  // 9. Closing modal while requestPermission is in flight MUST NOT leak pollTimer or listeners
  w.eval(`openPermissionPrimer('fullDiskAccess')`);
  await new Promise((r) => setTimeout(r, 20));
  modal.querySelector('[data-perm-action="request-now"]').click();
  w.eval(`closePermissionPrimer()`);
  await new Promise((r) => setTimeout(r, 40));
  const leakedPollAfterClose = w.eval(`Boolean(PERM_PRIMER_STATE.pollTimer || PERM_PRIMER_STATE.waiting)`);

  dom.window.close();
  return {
    errs: w.__errs,
    calPrimerStatus: calRes && calRes.status,
    primerOpenedBeforeCalSync,
    calBtnBefore,
    calExplanation,
    calGrantedState,
    continueText,
    calSyncCalledAfterGrant,
    modalClosedAfterContinue,
    axWaitingVisible,
    axAutoGranted,
    fdaHasRelaunchBtn,
    relaunchCalled,
    pluginPrimerKey,
    pluginPrimerOpen,
    overviewCount,
    overviewHasJargon: /EventKit|calendar\.local|ad-hoc|make app-install/.test(overviewText),
    primerClosedByEsc,
    onboardingStayedOpen,
    alreadyGrantedHasManageBtn,
    spuriousToastOnAlreadyGranted,
    openSettingsCalledFromGranted,
    leakedPollAfterClose,
  };
}

async function runBrowserFallbackScenario() {
  const dom = new JSDOM(data.html, {
    url: 'http://127.0.0.1:8765/#channels/browser',
    runScripts: 'dangerously',
    pretendToBeVisual: true,
    beforeParse(win) {
      win.__errs = [];
      win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
      win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
      win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
      win.cancelAnimationFrame = (id) => clearTimeout(id);
      win.fetch = async () => ({ ok: true, status: 200, json: async () => ({ items: [], total: 0, stats: {} }) });
    },
  });
  await new Promise((r) => setTimeout(r, 100));
  const w = dom.window;
  const doc = w.document;
  w.eval(`openPermissionPrimer('fullDiskAccess', { contextReason: '读取 Safari 浏览历史需要完全磁盘访问权限。' })`);
  await new Promise((r) => setTimeout(r, 20));
  const modal = doc.getElementById('permissionPrimerModal');
  const browserTipVisible = Boolean(modal.querySelector('.perm-browser-tip'));
  const hasSteps = modal.querySelectorAll('.perm-steps li').length >= 2;
  dom.window.close();
  return { errs: w.__errs, browserTipVisible, hasSteps };
}

Promise.all([runNativeScenario(), runBrowserFallbackScenario()])
  .then(([nativeOut, browserOut]) => {
    console.log(JSON.stringify({ nativeOut, browserOut }));
    process.exit(0);
  })
  .catch((e) => {
    console.error(e);
    process.exit(1);
  });
"""
    out = _run_jsdom_script(tmp_path, "rec266_perm", script)
    n = out["nativeOut"]
    b = out["browserOut"]

    assert n["errs"] == [], f"Native JSDOM errors: {n['errs']}"
    assert n["calPrimerStatus"] == "primer_opened"
    assert n["primerOpenedBeforeCalSync"] is True
    assert n["calBtnBefore"] == "立即授权"
    for text in ("完全访问", "不修改日程", "手动连接的本机助手", "服务商可能收到检索片段"):
        assert text in n["calExplanation"]
    assert "远程客户端无法读取新日程" in n["calExplanation"]
    assert "只读权限" not in n["calExplanation"]
    assert n["calGrantedState"] == "1"
    assert n["continueText"] == "立即同步日历与提醒"
    assert n["calSyncCalledAfterGrant"] is True
    assert n["modalClosedAfterContinue"] is True
    assert n["axWaitingVisible"] is True
    assert n["axAutoGranted"] is True
    assert n["fdaHasRelaunchBtn"] is True
    assert n["relaunchCalled"] is True
    assert n["pluginPrimerKey"] == "screenRecording"
    assert n["pluginPrimerOpen"] is True
    assert n["overviewCount"] == 5
    assert n["overviewHasJargon"] is False
    assert n["primerClosedByEsc"] is True
    assert n["onboardingStayedOpen"] is True
    assert n["alreadyGrantedHasManageBtn"] is True
    assert n["spuriousToastOnAlreadyGranted"] is False
    assert n["openSettingsCalledFromGranted"] is True
    assert n["leakedPollAfterClose"] is False

    assert b["errs"] == [], f"Browser JSDOM errors: {b['errs']}"
    assert b["browserTipVisible"] is True
    assert b["hasSteps"] is True
