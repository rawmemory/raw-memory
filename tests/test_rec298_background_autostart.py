"""Regression tests for REC-298: persistent background auto-start (LaunchAgent + Raw Memory.app LaunchAtLogin)."""

from __future__ import annotations

import hashlib
import json
import plistlib
import shlex
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_SCRIPT = REPO_ROOT / "scripts" / "install-beta.sh"
AGENT_INSTALL_DOC = REPO_ROOT / "docs" / "AGENT_INSTALL.md"


def test_workbench_startup_banner_removes_debug_and_hints_background_on_macos_tty(tmp_path: Path) -> None:
    from context_eval.cli import _format_workbench_startup_banner

    tty_macos = _format_workbench_startup_banner(
        "127.0.0.1",
        8765,
        tmp_path,
        system="Darwin",
        is_tty=True,
        env={},
    )
    assert "Debug" not in tty_macos
    assert "Raw Memory Workbench running at http://127.0.0.1:8765" in tty_macos
    assert "Raw Memory.app" in tty_macos
    assert "raw-collectors service install --port 8765" in tty_macos

    # Suppress interactive terminal tip when owned by Raw Memory.app, launchd, non-TTY, or Linux
    for system, is_tty, env in (
        ("Darwin", True, {"RAW_MEMORY_NATIVE_HOST": "1"}),
        ("Darwin", True, {"RAW_MEMORY_HOST_MODE": "app-owned"}),
        ("Darwin", True, {"XPC_SERVICE_NAME": "app.rawmemory.workbench"}),
        ("Darwin", False, {}),
        ("Linux", True, {}),
    ):
        banner = _format_workbench_startup_banner(
            "127.0.0.1",
            8765,
            tmp_path,
            system=system,
            is_tty=is_tty,
            env=env,
        )
        assert "Debug" not in banner
        assert "Raw Memory Workbench running at http://127.0.0.1:8765" in banner
        assert "Tip:" not in banner


def test_install_macos_services_avoids_8765_conflict_when_app_owned_and_reuses_existing_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from context_collectors import service as service_mod

    data_dir = tmp_path / "data"
    agents_dir = tmp_path / "LaunchAgents"
    iso_bin = data_dir / "runtime" / "bin"
    iso_bin.mkdir(parents=True)
    for exe in ("raw-memory", "raw-memory-eval", "raw-collectors"):
        p = iso_bin / exe
        p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        p.chmod(0o755)

    launchctl_calls: list[list[str]] = []

    def _fake_launchctl(args: list[str]) -> tuple[int, str, str]:
        launchctl_calls.append(list(args))
        if args and args[0] == "print":
            return 1, "", "not loaded"
        return 0, "", ""

    monkeypatch.setattr(service_mod.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(service_mod, "_run_launchctl", _fake_launchctl)
    # Simulate running from a packaged wheel runtime (no repo pyproject.toml)
    monkeypatch.setattr(service_mod, "_find_repo_root", lambda: None)

    # Case 1: Raw Memory.app currently owns :8765 -> plists written with RunAtLoad=False and NOT bootstrapped
    monkeypatch.setattr(
        service_mod,
        "_probe_workbench_health",
        lambda _port: {"reachable": True, "payload": {"status": "ok", "engine_host_mode": "app-owned"}},
    )
    res_app = service_mod.install_macos_services(
        data_dir=data_dir,
        agents_dir=agents_dir,
        workbench_port=8765,
        load=True,
        use_isolated_runtime=True,
    )
    assert res_app["isolated_runtime"]["install_target"] == "existing_runtime"
    by_label = {s["label"]: s for s in res_app["services"]}
    assert by_label[service_mod.WORKBENCH_LABEL]["managed_by"] == "RawMemoryApp"
    assert by_label[service_mod.WORKBENCH_LABEL]["conflict_avoided"] is True
    assert by_label[service_mod.WORKBENCH_LABEL]["loaded"] is False
    assert by_label[service_mod.COLLECTORS_LABEL]["managed_by"] == "RawMemoryApp"
    assert by_label[service_mod.COLLECTORS_LABEL]["loaded"] is False
    wb_plist_app = plistlib.loads((agents_dir / f"{service_mod.WORKBENCH_LABEL}.plist").read_bytes())
    col_plist_app = plistlib.loads((agents_dir / f"{service_mod.COLLECTORS_LABEL}.plist").read_bytes())
    assert wb_plist_app["RunAtLoad"] is False
    assert wb_plist_app["KeepAlive"] is False
    assert col_plist_app["RunAtLoad"] is False
    assert col_plist_app["KeepAlive"] is False
    # Never bootstrapped workbench/collectors while app-owned (only dream may bootstrap)
    bootstrapped_plists = [c[-1] for c in launchctl_calls if c and c[0] == "bootstrap"]
    assert all(service_mod.WORKBENCH_LABEL not in p and service_mod.COLLECTORS_LABEL not in p for p in bootstrapped_plists)

    # Case 2: Intel Mac / headless mode (no app-owned process on :8765) -> RunAtLoad=True & bootstrapped cleanly
    launchctl_calls.clear()
    monkeypatch.setattr(
        service_mod,
        "_probe_workbench_health",
        lambda _port: {"reachable": False, "error": "connection refused"},
    )
    res_headless = service_mod.install_macos_services(
        data_dir=data_dir,
        agents_dir=agents_dir,
        workbench_port=8765,
        load=True,
        use_isolated_runtime=True,
    )
    by_label_h = {s["label"]: s for s in res_headless["services"]}
    assert by_label_h[service_mod.WORKBENCH_LABEL]["loaded"] is True
    assert by_label_h[service_mod.COLLECTORS_LABEL]["loaded"] is True
    wb_plist_h = plistlib.loads((agents_dir / f"{service_mod.WORKBENCH_LABEL}.plist").read_bytes())
    col_plist_h = plistlib.loads((agents_dir / f"{service_mod.COLLECTORS_LABEL}.plist").read_bytes())
    assert wb_plist_h["RunAtLoad"] is True
    assert wb_plist_h["KeepAlive"] == {"SuccessfulExit": False}
    assert col_plist_h["RunAtLoad"] is True
    assert wb_plist_h["ProgramArguments"][0] == str(iso_bin / "raw-memory-eval")
    assert col_plist_h["ProgramArguments"][0] == str(iso_bin / "raw-collectors")


def _make_exec(path: Path, body: str) -> None:
    path.write_text("#!/bin/bash\nset -eu\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755)


def test_install_beta_intel_mac_registers_persistent_launchagents_and_checks_health(tmp_path: Path) -> None:
    root = tmp_path / "intel install"
    home = root / "home"
    assets = root / "artifacts"
    tools = root / "tools"
    bin_dir = root / "bin"
    for d in (home, assets, tools, bin_dir):
        d.mkdir(parents=True)

    wheel = "context_instrumentality-1.2.3b4-py3-none-any.whl"
    ext = "read-for-agent-mv3-v0.5.0.zip"
    (assets / wheel).write_bytes(b"synthetic wheel")
    with zipfile.ZipFile(assets / ext, "w") as zf:
        zf.writestr("manifest.json", json.dumps({"manifest_version": 3}))
    for asset in list(assets.iterdir()):
        digest = hashlib.sha256(asset.read_bytes()).hexdigest()
        asset.with_name(asset.name + ".sha256").write_text(f"{digest}  {asset.name}\n", encoding="utf-8")

    # Simulate Intel Mac (Darwin x86_64)
    _make_exec(tools / "uname", 'if [ "$1" = "-s" ]; then echo Darwin; else echo x86_64; fi')
    (root / "health.json").write_text(
        json.dumps(
            {
                "status": "ok",
                "service": "raw-memory-workbench",
                "engine_host_mode": "standalone",
                "version": "1.2.3b4",
                "data_dir": str(home / ".local/share/context-hub-v2"),
            }
        ),
        encoding="utf-8",
    )
    _make_exec(
        tools / "uv",
        r"""
case "$1" in
  --version) echo "uv 0.10.0" ;;
  venv)
    out="§{!#}/bin"
    mkdir -p "$out"
    printf '#!/bin/bash\nexit 0\n' > "$out/python"
    chmod 755 "$out/python" ;;
  pip)
    while [ "$1" != "--python" ]; do shift; done
    bin="$(dirname "$2")"
    for cli in raw-memory raw-memory-eval raw-vault; do
      printf '#!/bin/bash\nexit 0\n' > "$bin/$cli"
      chmod 755 "$bin/$cli"
    done
    cat > "$bin/raw-collectors" <<'EOF'
#!/bin/bash
echo "raw-collectors $*" >> "$FIXTURE/collector_calls.log"
exit 0
EOF
    chmod 755 "$bin/raw-collectors" ;;
  *) exit 9 ;;
esac""".replace("§", "$"),
    )
    _make_exec(
        tools / "curl",
        r"""
case "$*" in
  *aliyun.com*) echo 0.1 ;;
  *tuna.tsinghua*) echo 0.9 ;;
  *pypi.org*) echo 1.5 ;;
  *127.0.0.1:8765/api/v2/health*)
    echo "health_probe $*" >> "$FIXTURE/health_calls.log"
    # The port is unused on first install. Only the registered service can answer.
    grep -q 'service install --port 8765' "$FIXTURE/collector_calls.log" 2>/dev/null || exit 7
    cat "$FIXTURE/health.json"
    exit 0 ;;
  *) exit 22 ;;
esac""",
    )
    _make_exec(tools / "open", 'echo "open $*" >> "$FIXTURE/open_calls.log"; exit 0')

    env = {
        "PATH": f"{tools}:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(home),
        "FIXTURE": str(root),
        "LC_ALL": "C",
    }
    res = subprocess.run(
        [
            "bash",
            str(INSTALL_SCRIPT),
            "--tag",
            "v1.2.3-beta.4",
            "--skip-clip",
            "--skip-skill",
            "--bin-dir",
            str(bin_dir),
            "--local-dir",
            str(assets),
        ],
        env=env,
        text=True,
        capture_output=True,
        timeout=45,
    )
    assert res.returncode == 0, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    # Must invoke `raw-collectors --data-dir ... service install --port 8765` on Intel Mac
    calls_log = (root / "collector_calls.log").read_text(encoding="utf-8")
    assert "service install --port 8765" in calls_log
    # Must verify :8765 health with --noproxy '*'
    health_log = (root / "health_calls.log").read_text(encoding="utf-8")
    assert "--noproxy *" in health_log and "127.0.0.1:8765/api/v2/health" in health_log
    assert len(health_log.splitlines()) == 2
    assert "Persistent macOS background services are LIVE" in res.stdout + res.stderr
    assert "http://127.0.0.1:8765/#agents" in (root / "open_calls.log").read_text(encoding="utf-8")
    # Must NOT instruct user to manually start foreground workbench
    assert "Start Workbench via" not in res.stdout
    assert "LaunchAgent" in res.stdout or "后台常驻服务" in res.stdout

    # --no-launch on Intel Mac must skip service install completely (zero system side effects)
    (root / "collector_calls.log").unlink()
    (root / "health_calls.log").unlink()
    (root / "open_calls.log").unlink()
    res_nolaunch = subprocess.run(
        [
            "bash",
            str(INSTALL_SCRIPT),
            "--tag",
            "v1.2.3-beta.4",
            "--no-launch",
            "--skip-clip",
            "--skip-skill",
            "--bin-dir",
            str(bin_dir),
            "--local-dir",
            str(assets),
        ],
        env=env,
        text=True,
        capture_output=True,
        timeout=45,
    )
    assert res_nolaunch.returncode == 0, res_nolaunch.stderr
    nolaunch_calls = (
        (root / "collector_calls.log").read_text(encoding="utf-8")
        if (root / "collector_calls.log").exists()
        else ""
    )
    assert "service install" not in nolaunch_calls
    assert not (root / "health_calls.log").exists()
    assert not (root / "open_calls.log").exists()
    hint = next(line for line in res_nolaunch.stdout.splitlines() if "service install --port 8765" in line)
    assert shlex.split(hint.split("：", 1)[1]) == [
        str(bin_dir / "raw-collectors"),
        "--data-dir",
        str(home / ".local/share/context-hub-v2"),
        "service",
        "install",
        "--port",
        "8765",
    ]
    assert "后台常驻服务已自动启动" not in res_nolaunch.stdout


def test_agent_install_doc_uses_persistent_background_services_not_foreground_workbench() -> None:
    text = AGENT_INSTALL_DOC.read_text(encoding="utf-8")
    assert "raw-collectors service install --port 8765" in text
    assert "systemd --user" in text
    assert "Launch at Login" in text or "开机自动启动" in text
    assert "uv run raw-memory-eval workbench --port 8765" not in text


def test_swift_native_launch_at_login_bridge_and_conflict_guard() -> None:
    app_state = (REPO_ROOT / "native/RawMemoryApp/Sources/RawMemoryApp/AppState.swift").read_text(encoding="utf-8")
    engine_mgr = (REPO_ROOT / "native/RawMemoryApp/Sources/RawMemoryApp/EngineManager.swift").read_text(
        encoding="utf-8"
    )
    webview = (REPO_ROOT / "native/RawMemoryApp/Sources/RawMemoryApp/WorkbenchWebView.swift").read_text(
        encoding="utf-8"
    )

    assert '"launchAtLogin": launchAtLogin' in app_state
    assert '"launchAtLoginStatus": launchAtLoginStatusString()' in app_state
    assert "disableConflictingBackgroundLaunchAgents()" in app_state
    assert "func disableConflictingBackgroundLaunchAgents()" in engine_mgr
    # Must only remove conflicting workbench & collectors plists, never dream
    idx = engine_mgr.index("func disableConflictingBackgroundLaunchAgents()")
    block = engine_mgr[idx : idx + 700]
    assert "workbenchAgentLabel" in block and "collectorsAgentLabel" in block
    assert ".typeRegular" in block
    assert "dream" not in block.lower()
    assert 'case "setLaunchAtLogin":' in webview
    # RequiresApproval must not delete fallback plists prematurely
    req_idx = app_state.index("else if status == .requiresApproval")
    req_block = app_state[req_idx : req_idx + 280]
    assert "disableConflictingBackgroundLaunchAgents" not in req_block


def test_onboarding_settings_and_sidebar_launch_at_login_ui_jsdom() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    core_js = (REPO_ROOT / "packages/eval/src/context_eval/workbench_assets/core.js").read_text(encoding="utf-8")
    onboarding_js = (REPO_ROOT / "packages/eval/src/context_eval/workbench_assets/onboarding.js").read_text(
        encoding="utf-8"
    )
    # Run lightweight DOM verification in Node using a minimal DOM shim (zero external deps required)
    script = r"""
const fs = require("fs");
const vm = require("vm");

function makeEl(id, cls = "") {
  const listeners = {};
  const attrs = {};
  const classes = new Set(cls ? cls.split(/\s+/).filter(Boolean) : []);
  const el = {
    id,
    tagName: "DIV",
    innerHTML: "",
    textContent: "",
    dataset: {},
    style: {},
    classList: {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      toggle: (c, force) => { if (force === undefined) { classes.has(c) ? classes.delete(c) : classes.add(c); } else if (force) classes.add(c); else classes.delete(c); },
      contains: (c) => classes.has(c),
    },
    addEventListener: (ev, fn) => { (listeners[ev] = listeners[ev] || []).push(fn); },
    getAttribute: (k) => attrs[k] || null,
    setAttribute: (k, v) => { attrs[k] = String(v); },
    querySelector: () => null,
    querySelectorAll: () => [],
    contains: () => true,
    _emit: (ev, eventObj) => (listeners[ev] || []).forEach((fn) => fn(eventObj)),
  };
  return el;
}

const byId = {
  sidebar: makeEl("sidebar", "sidebar"),
  sidebarNav: makeEl("sidebarNav"),
  sidebarFoot: makeEl("sidebarFoot"),
  settingsModal: makeEl("settingsModal", "hidden"),
  settingsModalBody: makeEl("settingsModalBody"),
  onboardingOverlay: makeEl("onboardingOverlay", "hidden"),
  obReturnBar: makeEl("obReturnBar", "hidden"),
  toast: makeEl("toast", "hidden"),
};
const store = {};
const posted = [];
const toasts = [];

function buildCtx(withNativeBridge) {
  posted.length = 0;
  toasts.length = 0;
  const ctx = {
    console,
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
    Date,
    Math,
    JSON,
    Map,
    Set,
    Array,
    Object,
    String,
    Number,
    Boolean,
    RegExp,
    Promise,
    Error,
    URL,
    URLSearchParams,
    requestAnimationFrame: (fn) => setTimeout(fn, 0),
    cancelAnimationFrame: (id) => clearTimeout(id),
    location: { search: "", hash: "", pathname: "/", origin: "http://127.0.0.1:8765" },
    Element: class Element {},
    localStorage: {
      getItem: (k) => (k in store ? store[k] : null),
      setItem: (k, v) => { store[k] = String(v); },
      removeItem: (k) => { delete store[k]; },
    },
    document: {
      readyState: "complete",
      body: makeEl("body"),
      documentElement: makeEl("html"),
      getElementById: (id) => byId[id] || null,
      querySelector: (sel) => (sel === ".sidebar" ? byId.sidebar : null),
      querySelectorAll: () => [],
      addEventListener: () => {},
      createElement: () => makeEl("tmp"),
    },
    window: {
      location: { hash: "", pathname: "/", origin: "http://127.0.0.1:8765" },
      addEventListener: () => {},
      matchMedia: () => ({ matches: false, addEventListener: () => {} }),
      webkit: withNativeBridge ? {
        messageHandlers: {
          nativeAction: {
            postMessage: (msg) => {
              posted.push(msg);
              if (msg.action === "getStatus") {
                ctx.window.__onNativeActionResult({
                  requestId: msg.requestId,
                  ok: true,
                  nativeHost: true,
                  launchAtLogin: false,
                  launchAtLoginStatus: "notRegistered",
                  permissions: {},
                });
              } else if (msg.action === "setLaunchAtLogin") {
                ctx.window.__onNativeActionResult({
                  requestId: msg.requestId,
                  ok: true,
                  launchAtLogin: Boolean(msg.enabled),
                  launchAtLoginStatus: msg.enabled ? "enabled" : "notRegistered",
                  statusNote: msg.enabled ? "已开启登录时自动启动" : "已关闭登录时自动启动",
                });
              }
            },
          },
        },
      } : undefined,
    },
    fetch: async () => ({ ok: true, json: async () => ({ ok: true, sources: [] }) }),
    navigator: { clipboard: { writeText: async () => {} } },
  };
  ctx.globalThis = ctx;
  ctx.window.document = ctx.document;
  vm.createContext(ctx);
  vm.runInContext(fs.readFileSync(process.env.CORE_JS, "utf8"), ctx);
  vm.runInContext(fs.readFileSync(process.env.ONBOARDING_JS, "utf8"), ctx);
  vm.runInContext("globalThis.STATE = STATE; globalThis.ONBOARDING_STATE = ONBOARDING_STATE;", ctx);
  ctx.showToast = (m) => toasts.push(String(m));
  return ctx;
}

(async () => {
  // 1. Plain browser (no native bridge): must NOT show native-only LaunchAtLogin controls
  const webCtx = buildCtx(false);
  webCtx.STATE.nativeStatus = null;
  webCtx.renderSidebar();
  webCtx.renderSettingsModal();
  webCtx.ONBOARDING_STATE.open = true;
  webCtx.ONBOARDING_STATE.step = 4;
  webCtx.ONBOARDING_STATE.nativeHost = false;
  webCtx.renderOnboardingOverlay();
  if (byId.sidebarFoot.innerHTML.includes("sidebar-autostart-pill")) throw new Error("web should not show sidebar autostart pill");
  if (byId.settingsModalBody.innerHTML.includes("settings-autostart-row")) throw new Error("web should not show settings autostart row");
  if (byId.onboardingOverlay.innerHTML.includes("onboarding-autostart-card")) throw new Error("web should not show onboarding autostart card");

  // 2. macOS Raw Memory.app native host: shows Onboarding Step 4 card, Settings row, and dismissible sidebar pill
  delete store.rm_autostart_hint_dismissed;
  let mockLoginState = { launchAtLogin: false, launchAtLoginStatus: "notRegistered" };
  const macCtx = buildCtx(true);
  macCtx.window.webkit.messageHandlers.nativeAction.postMessage = (msg) => {
    posted.push(msg);
    if (msg.action === "getStatus") {
      macCtx.window.__onNativeActionResult({
        requestId: msg.requestId,
        ok: true,
        nativeHost: true,
        launchAtLogin: mockLoginState.launchAtLogin,
        launchAtLoginStatus: mockLoginState.launchAtLoginStatus,
        permissions: {},
      });
    } else if (msg.action === "setLaunchAtLogin") {
      mockLoginState = {
        launchAtLogin: Boolean(msg.enabled),
        launchAtLoginStatus: msg.enabled ? "enabled" : "notRegistered",
      };
      macCtx.window.__onNativeActionResult({
        requestId: msg.requestId,
        ok: true,
        launchAtLogin: mockLoginState.launchAtLogin,
        launchAtLoginStatus: mockLoginState.launchAtLoginStatus,
        statusNote: msg.enabled ? "已开启登录时自动启动" : "已关闭登录时自动启动",
      });
    }
  };
  await macCtx.refreshNativeHostStatus();
  macCtx.renderSidebar();
  macCtx.openSettingsModal();
  macCtx.ONBOARDING_STATE.open = true;
  macCtx.ONBOARDING_STATE.step = 4;
  macCtx.renderOnboardingOverlay();

  if (!byId.sidebarFoot.innerHTML.includes('data-testid="sidebar-autostart-pill"')) {
    throw new Error("native host with launchAtLogin=false should render sidebar-autostart-pill");
  }
  // Single-slot priority: update pill or telemetry invite suppresses autostart pill
  macCtx.STATE.telemetry = { should_show_upgrade_invite: true };
  macCtx.renderSidebar();
  if (byId.sidebarFoot.innerHTML.includes("sidebar-autostart-pill")) {
    throw new Error("telemetry invite must take single-slot priority over sidebar-autostart-pill");
  }
  macCtx.STATE.telemetry = { should_show_upgrade_invite: false };
  macCtx.renderSidebar();
  if (!byId.sidebarFoot.innerHTML.includes('data-testid="sidebar-autostart-pill"')) {
    throw new Error("sidebar-autostart-pill should return when higher-priority pills are absent");
  }
  // Dismissing the pill hides it permanently in localStorage
  macCtx.dismissAutostartPillNow();
  if (byId.sidebarFoot.innerHTML.includes("sidebar-autostart-pill")) {
    throw new Error("dismissAutostartPillNow must hide sidebar-autostart-pill");
  }
  delete store.rm_autostart_hint_dismissed;
  macCtx.renderSidebar();

  if (!byId.settingsModalBody.innerHTML.includes('data-testid="settings-autostart-row"')) {
    throw new Error("native host should render settings-autostart-row");
  }
  if (!byId.onboardingOverlay.innerHTML.includes('data-testid="onboarding-autostart-card"')) {
    throw new Error("native host Step 4 should render onboarding-autostart-card");
  }
  if (!byId.onboardingOverlay.innerHTML.includes("一键开启开机自启")) {
    throw new Error("expected one-click enable CTA in onboarding Step 4");
  }

  // Enable LaunchAtLogin via bridge -> updates Onboarding, Settings, and hides sidebar pill
  const res = await macCtx.setNativeLaunchAtLogin(true);
  if (!res || !res.ok || res.launchAtLogin !== true) throw new Error("setNativeLaunchAtLogin failed: " + JSON.stringify(res));
  if (!posted.some((m) => m.action === "setLaunchAtLogin" && m.enabled === true)) {
    throw new Error("expected setLaunchAtLogin message posted to nativeAction bridge");
  }
  if (byId.sidebarFoot.innerHTML.includes("sidebar-autostart-pill")) {
    throw new Error("sidebar-autostart-pill must disappear once launchAtLogin=true");
  }
  if (!byId.onboardingOverlay.innerHTML.includes("已开启开机自启")) {
    throw new Error("onboarding Step 4 must reflect enabled state");
  }
  if (!byId.settingsModalBody.innerHTML.includes("✓ 已开启")) {
    throw new Error("settings row must reflect enabled state");
  }

  // External disable to notRegistered (e.g. unchecking in macOS Menu Bar) -> must clear stale enabled note too
  mockLoginState = { launchAtLogin: false, launchAtLoginStatus: "notRegistered" };
  await macCtx._refreshOnboardingNativePerms();
  if (macCtx.STATE.nativeStatus.launchAtLogin !== false) {
    throw new Error("STATE.nativeStatus must update when externally disabled");
  }
  if (!byId.onboardingOverlay.innerHTML.includes("一键开启开机自启")) {
    throw new Error("onboarding Step 4 must revert to enable CTA when externally disabled (no stale || true)");
  }
  if (byId.onboardingOverlay.innerHTML.includes("已开启登录时自动启动")) {
    throw new Error("stale enabled note must be cleared when externally disabled to notRegistered");
  }

  // External transition to requiresApproval -> shows Login Items guidance
  mockLoginState = { launchAtLogin: false, launchAtLoginStatus: "requiresApproval" };
  await macCtx._refreshOnboardingNativePerms();
  if (!byId.onboardingOverlay.innerHTML.includes("登录项")) {
    throw new Error("requiresApproval guidance must render in onboarding Step 4");
  }
  console.log("REC298_UI_OK");
})().catch((e) => { console.error(e); process.exit(1); });
"""
    assert "setNativeLaunchAtLogin" in core_js
    assert "onboarding-autostart-card" in onboarding_js
    res = subprocess.run(
        [node, "-e", script],
        env={
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
            "CORE_JS": str(REPO_ROOT / "packages/eval/src/context_eval/workbench_assets/core.js"),
            "ONBOARDING_JS": str(REPO_ROOT / "packages/eval/src/context_eval/workbench_assets/onboarding.js"),
        },
        text=True,
        capture_output=True,
        timeout=20,
    )
    assert res.returncode == 0 and "REC298_UI_OK" in res.stdout, f"stdout={res.stdout}\nstderr={res.stderr}"
