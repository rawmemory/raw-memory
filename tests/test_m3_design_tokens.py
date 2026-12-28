"""Tests for REC-145 / REC-177: Gemini App Neutral Material Design 3 Tokens, Detached Sidebar, Single-Layer Containers & 4-Type Button Kit."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from context_eval.workbench import _render_workbench_html

_ASSETS_DIR = Path(__file__).resolve().parents[1] / "packages" / "eval" / "src" / "context_eval" / "workbench_assets"
_CSS_PATH = _ASSETS_DIR / "workbench.css"
_AGENTS_JS_PATH = _ASSETS_DIR / "agents_plugins.js"


def _parse_css_custom_props(block: str) -> dict[str, str]:
    props: dict[str, str] = {}
    for match in re.finditer(r"(--[a-zA-Z0-9_-]+)\s*:\s*([^;]+);", block):
        props[match.group(1)] = match.group(2).strip()
    return props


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


def _extract_rule_block(css: str, selector: str) -> str:
    pattern = re.compile(rf"(?:^|\n)\s*{re.escape(selector)}\s*\{{([^}}]*)\}}", re.MULTILINE)
    matches = pattern.findall(css)
    assert matches, f"CSS rule block not found for selector: {selector}"
    return "\n".join(matches)


def test_m3_token_layer_light_dark_and_guards() -> None:
    css = _CSS_PATH.read_text(encoding="utf-8")

    # 1. Balanced braces & zero CDN / external assets
    assert css.count("{") == css.count("}"), "Unbalanced CSS braces in workbench.css"
    assert ".hidden { display: none !important; }" in css, "Global .hidden guard must be preserved verbatim"
    assert not re.search(
        r"https?://(?:fonts\.googleapis|fonts\.gstatic|cdn\.|unpkg\.com|cdn\.jsdelivr|cdnjs\.cloudflare|esm\.sh)",
        css,
        flags=re.IGNORECASE,
    ), "External CDN / webfont URLs are forbidden in local-first workbench.css"

    # 2. Core Gemini App Neutral M3 --md-sys-* tokens defined for Light and Dark modes (REC-177)
    required_tokens = (
        "--md-sys-typescale-font-sans",
        "--md-sys-typescale-font-mono",
        "--md-sys-motion-ease-standard",
        "--md-sys-shape-corner-xs",
        "--md-sys-shape-corner-sm",
        "--md-sys-shape-corner-md",
        "--md-sys-shape-corner-lg",
        "--md-sys-shape-corner-xl",
        "--md-sys-shape-corner-full",
        "--md-sys-color-surface-base",
        "--md-sys-color-surface-card",
        "--md-sys-color-surface-sidebar",
        "--md-sys-color-surface-overlay",
        "--md-sys-color-surface-container",
        "--md-sys-color-surface-container-high",
        "--md-sys-color-primary",
        "--md-sys-color-on-primary",
        "--md-sys-color-secondary-container",
        "--md-sys-color-on-secondary-container",
        "--md-sys-color-tonal-btn",
        "--md-sys-color-chip-selected",
        "--md-sys-color-selected-card-bg",
        "--md-sys-color-selected-card-border",
        "--md-sys-color-accent",
        "--md-sys-color-accent-container",
        "--md-sys-color-error",
        "--md-sys-color-error-container",
        "--md-sys-color-error-outline",
        "--md-sys-elevation-1",
        "--md-sys-elevation-sidebar",
        "--md-sys-elevation-3",
        "--md-sys-card-highlight",
    )
    for tok in required_tokens:
        assert f"{tok}:" in css, f"Missing M3 token {tok} in workbench.css"

    # Verify Light mode uses macOS Gemini App 95% achromatic neutral palette (no blue-gray/cobalt cast)
    root_match = re.search(r"  :root\s*\{([\s\S]*?)\n  \}", css)
    assert root_match is not None, "Missing :root Light token block"
    light_props = _parse_css_custom_props(root_match.group(1))
    expected_light = {
        "--md-sys-color-surface-base": "#F4F4F5",
        "--md-sys-color-surface-sidebar": "#FFFFFF",
        "--md-sys-color-surface-card": "#FFFFFF",
        "--md-sys-color-surface-container-high": "#EBEBED",
        "--md-sys-color-on-surface": "#1F1F1F",
        "--md-sys-color-primary": "#1F1F1F",
        "--md-sys-color-on-primary": "#FFFFFF",
        "--md-sys-color-secondary-container": "#E8E8EA",
        "--md-sys-color-on-secondary-container": "#1F1F1F",
        "--md-sys-color-tonal-btn": "#EBEBED",
        "--md-sys-color-chip-selected": "#E6E6EA",
        "--md-sys-color-accent": "#1A73E8",
        "--md-sys-color-ok": "#18794E",
        "--md-sys-color-ok-container": "#EBF6F0",
        "--md-sys-color-warn": "#9A5B13",
        "--md-sys-color-warn-container": "#FBF3E4",
        "--md-sys-color-error": "#B42318",
        "--md-sys-color-error-container": "#FDF2F2",
    }
    for key, val in expected_light.items():
        assert light_props.get(key) == val, f"Light token {key}: expected {val!r}, got {light_props.get(key)!r}"

    # Verify Dark theme override defines canonical Gemini Dark neutral surfaces & exact parity with media query
    dark_match = re.search(r':root\[data-theme="dark"\]\s*\{([\s\S]*?)\n  \}', css)
    assert dark_match is not None, 'Missing :root[data-theme="dark"] token block'
    dark_props = _parse_css_custom_props(dark_match.group(1))

    media_dark_match = re.search(
        r'@media\s*\(prefers-color-scheme:\s*dark\)\s*\{\s*:root:not\(\[data-theme="light"\]\)\s*\{([\s\S]*?)\n    \}\s*\n  \}',
        css,
    )
    assert media_dark_match is not None, "Missing @media (prefers-color-scheme: dark) token block"
    media_dark_props = _parse_css_custom_props(media_dark_match.group(1))
    assert dark_props == media_dark_props, (
        "Dark token drift between @media (prefers-color-scheme: dark) and :root[data-theme=\"dark\"]"
    )

    expected_dark = {
        "--md-sys-color-surface-base": "#131314",
        "--md-sys-color-surface-sidebar": "#1B1C1E",
        "--md-sys-color-surface-card": "#1E1F20",
        "--md-sys-color-surface-container-high": "#27282A",
        "--md-sys-color-on-surface": "#E3E3E3",
        "--md-sys-color-primary": "#E3E3E3",
        "--md-sys-color-on-primary": "#131314",
        "--md-sys-color-secondary-container": "#2D2E30",
        "--md-sys-color-on-secondary-container": "#F1F1F2",
        "--md-sys-color-tonal-btn": "#2B2C2F",
        "--md-sys-color-chip-selected": "#303134",
        "--md-sys-color-accent": "#8AB4F8",
        "--md-sys-color-ok": "#81C995",
        "--md-sys-color-ok-container": "#1A2B22",
        "--md-sys-color-warn": "#F6C873",
        "--md-sys-color-warn-container": "#2D2518",
        "--md-sys-color-error": "#F28B82",
        "--md-sys-color-error-container": "#331E20",
    }
    for key, val in expected_dark.items():
        assert dark_props.get(key) == val, f"Dark token {key}: expected {val!r}, got {dark_props.get(key)!r}"
    assert "--md-sys-card-highlight" in dark_props, "Missing dark-mode --md-sys-card-highlight"

    # Guard against regression to loud cobalt-blue / baby-blue / blue-slate surfaces
    for forbidden in ("#0B57D0", "#DCE7FA", "#D3E3FD", "#ECEEF2", "#111216", "#1E212B", "#1F3557"):
        assert forbidden.lower() not in css.lower(), f"Forbidden legacy blue-cast token {forbidden} found in workbench.css"

    # Verify backward-compatible aliases map cleanly to Gemini Neutral & Restrained Accent tokens
    for alias in (
        "--bg: var(--md-sys-color-surface-base)",
        "--sidebar: var(--md-sys-color-surface-sidebar)",
        "--card: var(--md-sys-color-surface-card)",
        "--accent: var(--md-sys-color-accent)",
        "--accent-soft: var(--md-sys-color-accent-container)",
        "--red: var(--md-sys-color-error)",
    ):
        assert alias in css, f"Missing M3 legacy alias {alias!r}"

    # Verify Agents Studio KPI numbers use calm primary ink (no rainbow inline style="color:...")
    agents_js = _AGENTS_JS_PATH.read_text(encoding="utf-8")
    assert not re.search(r'class="agent-stat-num"[^>]*style="[^"]*color:', agents_js), (
        "Agents Studio .agent-stat-num must use clean primary ink without rainbow inline colors"
    )


def test_m3_four_type_button_primitives_and_harmonized_controls() -> None:
    css = _CSS_PATH.read_text(encoding="utf-8")

    # Type 1: Segmented Control
    seg_block = _extract_rule_block(css, ".md-seg")
    assert "height: 32px" in seg_block
    assert "--md-sys-color-surface-container-high" in seg_block
    assert ".md-seg-btn" in css and ".md-seg__btn" in css
    sub_seg = _extract_rule_block(css, ".sub-seg")
    assert "height: 32px" in sub_seg and "--md-sys-color-surface-container-high" in sub_seg

    # Type 2: Switch & Filter Chips
    sw_block = _extract_rule_block(css, ".md-switch")
    assert "width: 38px" in sw_block and "height: 22px" in sw_block
    chip_block = _extract_rule_block(css, ".md-chip")
    assert "--md-sys-shape-corner-xs" in chip_block and "height: 28px" in chip_block
    kind_flt = _extract_rule_block(css, ".kind-flt")
    assert "--md-sys-shape-corner-xs" in kind_flt
    ma_flt = _extract_rule_block(css, ".ma-filter-pill")
    assert "--md-sys-shape-corner-xs" in ma_flt

    # Type 3: 3-Tier Action Buttons (Filled / Tonal / Outlined / Text / Compact)
    btn_block = _extract_rule_block(css, ".md-btn")
    assert "height: 32px" in btn_block and "--md-sys-shape-corner-full" in btn_block
    for variant in (".md-btn--filled", ".md-btn--tonal", ".md-btn--outlined", ".md-btn--text", ".md-btn--compact"):
        assert variant in css, f"Missing M3 button primitive {variant}"
    pill_block = _extract_rule_block(css, ".pill")
    assert "height: 32px" in pill_block and "--md-sys-shape-corner-full" in pill_block
    act_btn = _extract_rule_block(css, ".act-btn")
    assert "height: 28px" in act_btn and "--md-sys-color-outline" in act_btn

    # Type 4: Isolated Destructive & Icon Button
    danger_block = _extract_rule_block(css, ".md-btn--danger")
    assert "--md-sys-color-error-outline" in danger_block and "--md-sys-color-error" in danger_block
    assert ".md-icon-btn" in css
    pill_danger = _extract_rule_block(css, ".pill.danger")
    assert "--md-sys-color-error-outline" in pill_danger


def test_detached_sidebar_single_layer_containers_and_macos_clearance() -> None:
    css = _CSS_PATH.read_text(encoding="utf-8")

    # 1. Detached Standalone Rounded Sidebar Container on Z0
    shell_block = _extract_rule_block(css, ".app-shell")
    assert "padding: 10px" in shell_block
    assert "column-gap: 10px" in shell_block
    assert "--md-sys-color-surface-base" in shell_block

    sb_block = _extract_rule_block(css, ".sidebar")
    assert "border-radius: var(--md-sys-shape-corner-lg)" in sb_block
    assert "--md-sys-color-surface-sidebar" in sb_block
    assert "--md-sys-elevation-sidebar" in sb_block
    assert "height: 100%" in sb_block

    sb_active = _extract_rule_block(css, ".sb-item.on")
    assert "--md-sys-color-secondary-container" in sb_active
    assert "box-shadow: none" in sb_active

    # 2. macOS Native Traffic-Light Clearance, Concentric Sidebar Inset & Unified Toolbar Guard (REC-178)
    native_shell = _extract_rule_block(css, "body.native-macos .app-shell")
    assert "padding: 8px" in native_shell
    native_sb = _extract_rule_block(css, "body.native-macos .sb-head")
    assert "padding-top: 44px" in native_sb
    assert "-webkit-app-region: drag" in native_sb
    assert "-webkit-app-region: no-drag" in css
    native_view = _extract_rule_block(css, "body.native-macos .view:not(.flush)")
    assert "padding-top: 24px" in native_view
    assert "body.native-macos .ma-topbar" in css

    swift_wv_path = (
        Path(__file__).resolve().parents[1]
        / "native"
        / "RawMemoryApp"
        / "Sources"
        / "RawMemoryApp"
        / "WorkbenchWebView.swift"
    )
    swift_src = swift_wv_path.read_text(encoding="utf-8")
    for expected_swift in (
        'NSToolbar.Identifier("RawMemoryUnifiedTitlebar")',
        "win.toolbarStyle = .unified",
        "win.titleVisibility = .hidden",
        "win.titlebarAppearsTransparent = true",
        "win.titlebarSeparatorStyle = .none",
        "win.styleMask.insert(.fullSizeContentView)",
        "toolbar.displayMode = .iconOnly",
        ".frame(width: 92, height: 24)",
    ):
        assert expected_swift in swift_src, f"Missing native macOS unified titlebar guard {expected_swift!r}"
    assert "showsBaselineSeparator" not in swift_src, (
        "Deprecated macOS 15 NSToolbar.showsBaselineSeparator must not be used; use win.titlebarSeparatorStyle = .none"
    )

    # 3. Strict Single-Layer Containers (ZERO 2-layer box-in-box nesting)
    diff_outer = _extract_rule_block(css, ".feed-diff-card")
    assert "background: transparent" in diff_outer and "border: 0" in diff_outer
    diff_item = _extract_rule_block(css, ".fd-item")
    assert "--md-sys-color-surface-card" in diff_item and "--card-shadow" in diff_item

    qs_step = _extract_rule_block(css, ".qs-step")
    assert "background: transparent" in qs_step and "border: 0" in qs_step

    ma_branch = _extract_rule_block(css, ".ma-branch")
    assert "background: transparent" in ma_branch and "border: 0" in ma_branch
    ma_leaf_list = _extract_rule_block(css, ".ma-leaf-list")
    assert "--md-sys-color-surface-card" in ma_leaf_list and "--card-shadow" in ma_leaf_list

    prov_sec = _extract_rule_block(css, 'section.list[aria-label="原文溯源"]')
    assert "background: transparent" in prov_sec and "border: 0" in prov_sec
    ep_card = _extract_rule_block(css, ".ma-ep-card")
    assert "background: transparent" in ep_card and "border: 0" in ep_card
    ev_card = _extract_rule_block(css, ".ma-ev-card")
    assert "--md-sys-color-surface-card" in ev_card and "--card-shadow" in ev_card


def test_m3_workbench_jsdom_zero_errors_and_theme_rendering(tmp_path: Path) -> None:
    node_bin = shutil.which("node")
    jsdom_dir = _find_jsdom_node_modules()
    assert node_bin, "node binary required for JSDOM M3 smoke test"
    assert jsdom_dir is not None, "jsdom package required under extensions/browser/node_modules"

    wb_html = _render_workbench_html()
    assert "--md-sys-color-surface-base" in wb_html
    assert ".md-btn--filled" in wb_html

    payload_path = tmp_path / "m3_html.json"
    payload_path.write_text(json.dumps({"html": wb_html}), encoding="utf-8")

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
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.navigator.clipboard = { writeText: async () => {} };
    win.fetch = async (url) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: {} });
      if (u.startsWith('/api/memory/atlas')) return ok({ memories: [], decisions: [], summary: {}, user_profile: {}, project_profiles: {} });
      if (u.startsWith('/api/channels/status')) return ok({ channels: [], im_sessions: [], doctors: {} });
      if (u.startsWith('/api/agents/status')) return ok({ clients: [], connected_count: 0, installed_count: 0 });
      if (u.startsWith('/api/plugins')) return ok({ plugins: [] });
      if (u.startsWith('/api/vault/status')) return ok({ unlocked: false, pending_requests: [], pending_requests_count: 0 });
      return ok({});
    };
  },
});

setTimeout(() => {
  const doc = dom.window.document;
  if (!doc.querySelector('.app-shell') || !doc.querySelector('.sidebar') || !doc.querySelector('.app-main')) {
    throw new Error('Core detached sidebar shell elements missing');
  }
  // Toggle light & dark themes via real Workbench applyTheme()
  dom.window.eval('STATE.theme = "dark"; applyTheme();');
  if (doc.documentElement.getAttribute('data-theme') !== 'dark') {
    throw new Error('Expected data-theme="dark" after applyTheme()');
  }
  dom.window.eval('STATE.theme = "light"; applyTheme();');
  if (doc.documentElement.getAttribute('data-theme') !== 'light') {
    throw new Error('Expected data-theme="light" after applyTheme()');
  }
  if (dom.window.__errs.length) {
    console.error('Runtime errors:', dom.window.__errs);
    process.exit(1);
  }
}, 120);
"""

    env = os.environ.copy()
    existing_np = env.get("NODE_PATH", "")
    env["NODE_PATH"] = f"{jsdom_dir}{os.pathsep}{existing_np}" if existing_np else str(jsdom_dir)
    res = subprocess.run(
        [node_bin, "-e", script, str(payload_path)],
        capture_output=True,
        text=True,
        env=env,
        timeout=25.0,
    )
    assert res.returncode == 0, f"M3 JSDOM test failed:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}"


def test_rec186_cross_tab_margin_and_responsive_spacing_rules() -> None:
    """REC-186: Guard cross-tab top header baseline, 20px Atlas inset, 1280px Graph inspector, 2-col Profiles, AI Chat chip strip, sidebar fade & grid gaps."""
    css = _CSS_PATH.read_text(encoding="utf-8")

    # 1. Cross-tab top baseline (y=34px) & 20px Memory Atlas outer inline alignment
    assert "body.native-macos .ma-topbar { padding-top: 22px; }" in css
    ma_topbar = _extract_rule_block(css, ".ma-topbar")
    assert "padding: 10px 20px 12px" in ma_topbar
    ma_profile = _extract_rule_block(css, ".ma-profile-strip")
    assert "margin: 10px 20px 0" in ma_profile
    ma_tree_scroll = _extract_rule_block(css, ".ma-tree-scroll")
    assert "padding: 14px 14px 28px 20px" in ma_tree_scroll
    ma_graph_col = _extract_rule_block(css, ".ma-graph-col")
    assert "margin: 12px 0 0 20px" in ma_graph_col

    # 2. Memory Atlas right sheet 28px inline axis parity + <= 1280px responsive inspector rules
    sheet_head = _extract_rule_block(css, ".ma-sheet-head")
    detail_scroll = _extract_rule_block(css, ".ma-detail-scroll")
    assert "padding: 10px 28px" in sheet_head
    assert "padding: 22px 28px 48px" in detail_scroll

    mq_1280 = re.search(r"@media\s*\(max-width:\s*1280px\)\s*\{([\s\S]*?)\n  \}", css)
    assert mq_1280 is not None, "Missing @media (max-width: 1280px) responsive Memory Atlas block"
    mq_body = mq_1280.group(1)
    assert "minmax(0, 1.2fr) minmax(290px, 0.85fr)" in mq_body
    assert "padding: 10px 20px" in mq_body
    assert "padding: 18px 20px 36px" in mq_body
    assert "font-size: 16.5px" in mq_body and "overflow-wrap: anywhere" in mq_body
    assert css.index("@media (max-width: 1280px)") < css.index("@media (max-width: 960px)"), (
        "@media (max-width: 1280px) must precede @media (max-width: 960px)"
    )

    # 3. Vault auth card tightened padding & full-column alignment (no dead 440px max-width)
    vault_auth = _extract_rule_block(css, ".vault-auth-card")
    assert "margin: 0 auto 20px" in vault_auth
    assert "padding: 16px 20px" in vault_auth
    assert "max-width: 440px" not in vault_auth
    assert ".vault-auth-err:empty { display: none; }" in css

    # 4. Profiles 2-column spacious grid & harmonized 12px multi-column card grid gaps
    prof_grid = _extract_rule_block(css, ".prof-grid")
    assert "minmax(360px, 1fr)" in prof_grid and "gap: 12px" in prof_grid
    agent_stat_grid = _extract_rule_block(css, ".agent-stat-grid")
    assert "gap: 12px" in agent_stat_grid
    agent_grid = _extract_rule_block(css, ".agent-grid")
    assert "gap: 12px" in agent_grid

    # 5. Filter chip strips wrap cleanly without right-edge clipping
    mid_chips = _extract_rule_block(css, ".mid-head > div:has(> .md-chip)")
    assert "flex-wrap: wrap !important" in mid_chips
    assert "overflow-x: visible" in mid_chips
    assert "flex: none" in _extract_rule_block(css, ".mid-head > div:has(> .md-chip) > .md-chip")

    # 6. Sidebar expanded bottom fade mask & 18px bottom padding
    sb_scroll = _extract_rule_block(css, ".sb-scroll")
    assert "padding: 2px 10px 18px" in sb_scroll
    assert "mask-image: linear-gradient(to bottom, #000 calc(100% - 14px), transparent)" in sb_scroll


def test_four_level_elevation_scrims_and_visual_craft_guards() -> None:
    """Guard 4-level elevation tokens, scrim parity, single perimeter borders, and shell polish."""
    css = _CSS_PATH.read_text(encoding="utf-8")
    html = (_ASSETS_DIR / "index.html").read_text(encoding="utf-8")

    # 1. New 4-level elevation & focus/scrim tokens present in Light & Dark
    for tok in (
        "--md-sys-elevation-0",
        "--md-sys-elevation-1-hover",
        "--md-sys-elevation-2",
        "--md-sys-color-scrim",
        "--md-sys-focus-ring",
    ):
        assert f"{tok}:" in css, f"Missing elevation/scrim token {tok} in workbench.css"

    # 2. No redundant 0 0 0 1px double halo in sidebar or dark elevation-3
    dark_match = re.search(r':root\[data-theme="dark"\]\s*\{([\s\S]*?)\n  \}', css)
    assert dark_match is not None
    dark_props = _parse_css_custom_props(dark_match.group(1))
    assert "0 0 0 1px" not in dark_props["--md-sys-elevation-sidebar"]
    assert "0 0 0 1px" not in dark_props["--md-sys-elevation-3"]
    assert dark_props["--md-sys-elevation-1"] == "0 1px 2px rgba(0, 0, 0, 0.36), 0 2px 6px rgba(0, 0, 0, 0.20)"

    # 3. Scrim & L3 modal alignment (including .chub-preview-backdrop dark-mode fix)
    for sel in (".modal-bg", ".cmdk-bg", ".chub-preview-backdrop"):
        blk = _extract_rule_block(css, sel)
        assert "--md-sys-color-scrim" in blk, f"{sel} must use var(--md-sys-color-scrim)"
        assert "backdrop-filter: blur(8px)" in blk, f"{sel} must apply backdrop-filter blur"

    chub_modal = _extract_rule_block(css, ".chub-preview-modal")
    assert "--md-sys-color-surface-overlay" in chub_modal
    assert "--md-sys-elevation-3" in chub_modal
    assert "--md-sys-shape-corner-xl" in chub_modal

    # 4. Level 2 surfaces & bottom-right toast clearance
    for sel in (".pop-menu", ".kn-inspector.is-drawer", ".kn-atlas-inspector", ".kn-atlas-dock", ".toast"):
        blk = _extract_rule_block(css, sel)
        assert "--md-sys-elevation-2" in blk, f"{sel} must use Level 2 elevation"

    toast_blk = _extract_rule_block(css, ".toast")
    assert "right: 20px" in toast_blk and "bottom: 54px" in toast_blk and "left: auto" in toast_blk

    # 5. Non-card pills drop card shadow; recessed user turn drops shadow; focus ring deduped
    assert "--card-shadow" not in _extract_rule_block(css, ".hb-sched-pill")
    assert "--card-shadow" not in _extract_rule_block(css, ".mv2-proj-pill.on")
    assert "--md-sys-elevation-0" in _extract_rule_block(css, ".ai-turn.user")
    assert "var(--md-sys-elevation-1), var(--md-sys-focus-ring)" in _extract_rule_block(css, ".mv2-search-pill:focus-within")
    assert "outline: none" in _extract_rule_block(css, ".chub-input:focus")

    # 6. macOS Knowledge clearance, Plan A+ Today layout, Graph popover/legend, checkboxes & zero var(--mono)
    assert "body.native-macos .kn-topbar { padding-top: 22px; }" in css
    assert "grid-template-columns: minmax(0, 1fr) 336px" in _extract_rule_block(css, ".hb-grid")
    assert "--card-shadow" in _extract_rule_block(css, ".hb-fcard")
    assert "--card-shadow" in _extract_rule_block(css, ".hb-rail-card")
    assert ".hb-omni" not in css and "#hb-pillars-host" not in css
    # The settings page owns its spacing. An empty Today slot must not shift the feed.
    assert "margin: 0" in _extract_rule_block(css, "#tab-organize .dream-strip")
    assert 'id="dream-status-host"' in html.split('id="tab-organize"', 1)[1].split("</section>", 1)[0]
    assert "minmax(min(100%, 320px), 1fr)" in _extract_rule_block(css, "#tab-organize .dc-form-grid")
    assert "min-width: 176px" in _extract_rule_block(css, ".mg-edge-pop")
    assert ".mg-leg-dot.amber" in css and ".mg-leg-line.solid" in css
    assert "accent-color: var(--switch-on)" in css
    assert "var(--mono)" not in css

    # 7. HTML shell hygiene: pure .md-icon-btn in sidebar, no meta-comment, M3 debug seg & modal buttons
    assert 'class="md-icon-btn icon-btn"' not in html
    assert "日常界面默认折叠隐藏" not in html
    assert 'id="debugSubNav"' in html and 'class="md-seg" id="debugSubNav"' in html
    assert '<title>Raw Memory · 所有 AI 助手的统一本地记忆</title>' in html
