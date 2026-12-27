"""Regression tests for PR 2: REC-273 (AI Chat), REC-277 (Voice), and REC-278 (Calendar) redesign."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from context_eval.workbench import _render_workbench_html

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


def test_pr2_css_and_js_hygiene() -> None:
    node_bin = shutil.which("node")
    assert node_bin
    chk = subprocess.run([node_bin, "--check", str(_CHANNELS_JS)], capture_output=True, text=True, timeout=10.0)
    assert chk.returncode == 0, chk.stderr

    js_src = _CHANNELS_JS.read_text(encoding="utf-8")
    assert not re.search(r"\bon(?:click|change|input|keydown|dblclick|submit)\s*=", js_src, re.IGNORECASE)

    css = _CSS_PATH.read_text(encoding="utf-8")
    assert css.count("{") == css.count("}")
    for token in (
        ".ch-tool-fold",
        ".ch-tool-fold--turns",
        ".ch-voice-stream",
        ".ch-voice-para-row",
        ".ch-voice-ts",
        ".ch-chip-muted",
        ".list.ch-cal-list",
        ".ch-cal-row",
        ".ch-cal-act-slot",
        ".ch-cal-tag",
        ".ch-legacy-label",
    ):
        assert token in css, f"Missing PR2 CSS rule: {token}"


def test_rec273_ai_chat_dropdown_filters_tool_folding_and_hover_actions_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#channels/ai_chat',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.__errs = [];
    win.__copied = [];
    win.__provQueries = [];
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.navigator.clipboard = { writeText: async (v) => { win.__copied.push(String(v)); } };
    const now = Date.now();

    win.fetch = async (url) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/channels/status')) {
        return ok({
          channels: [{ source: 'ai_chat', label: 'AI 对话', collector_name: 'ai_chat', counts: { total: 4 }, is_plugin: false, category: 'core' }],
          im_sessions: [],
          doctors: {},
        });
      }
      if (u.startsWith('/api/channels/ai_chat/sessions')) {
        const parsed = new URL(u, 'http://127.0.0.1:8765');
        win.__provQueries.push(parsed.searchParams.get('provider') || 'all');
        return ok({
          total_sessions: 2,
          total_turns: 5,
          by_provider: { claude_code: 1, codex: 1 },
          sessions: [
            {
              session_id: 'ai_s1',
              provider: 'claude_code',
              title: '**Refactor** __init__.py channels layout cleanly',
              preview: 'Shipped PR2 tool folding',
              project: 'raw-memory',
              turn_count: 4,
              user_turns: 1,
              privacy_tier: 'shareable',
              last_t_start: now - 5000,
            },
            {
              session_id: 'ai_s2',
              provider: 'codex',
              title: 'Check tests',
              preview: 'All green',
              turn_count: 1,
              user_turns: 1,
              privacy_tier: 'local_only',
              last_t_start: now - 9000,
            },
          ],
        });
      }
      if (u.includes('/api/channels/ai_chat/session/ai_s1/turns')) {
        return ok({
          total_turns: 4,
          turns: [
            { id: 't1', role: 'user', turn_index: 0, provider: 'claude_code', body_text: 'Please check the layout.', t_start: now - 8000, privacy_tier: 'shareable', derived_count: 1 },
            { id: 't2', role: 'assistant', turn_index: 1, provider: 'claude_code', body_text: '[tool_call: read_file] {"path":"channels.js"}', t_start: now - 7000, privacy_tier: 'shareable' },
            { id: 't3', role: 'assistant', turn_index: 2, provider: 'claude_code', body_text: '[tool_result: read_file]\n420 lines\ndiff --git a/x b/x', t_start: now - 6500, privacy_tier: 'shareable' },
            { id: 't3b', role: 'assistant', turn_index: 3, provider: 'claude_code', body_text: '[tool_result (error, exit=1)]\nTraceback: sample error', t_start: now - 6200, privacy_tier: 'shareable' },
            { id: 't4', role: 'assistant', turn_index: 4, provider: 'claude_code', body_text: '[tool_call: run_command] pytest\n[tool_result: run_command]\n12 passed\n\nSee [thinking](https://example.com) and code:\n```\n[tool_call: read_file] literal inside fence\n```\nEverything looks clean now.', t_start: now - 5000, privacy_tier: 'local_only' },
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

  const railHead = chTab.querySelector('.mid-head.ch-rail-head');
  const railHasSeg = Boolean(railHead && railHead.querySelector('.md-seg'));
  const railHasProviderChipWall = Boolean(railHead && railHead.querySelector('.md-chip'));
  const filterBtnCount = railHead ? railHead.querySelectorAll('.ch-filter-row .ch-filter-btn').length : 0;
  const noVisibilityMenu = !chTab.querySelector('[data-ch-action*="privacy"], [data-action*="privacy"]');
  const canWithdrawSession = Boolean(chTab.querySelector('[data-ch-action="withdraw-ai-session"][data-session-id="ai_s1"]'));

  // Open provider dropdown, verify normalized label & select codex
  chTab.querySelector('[data-ch-action="toggle-ai-provider-menu"]').click();
  const provMenuItems = Array.from(chTab.querySelectorAll('.ch-filter-pop--left [role="menuitemradio"]')).map((el) => el.textContent.trim());
  chTab.querySelector('[data-action="filter-ai-provider"][data-provider="codex"]').click();
  await new Promise((r) => setTimeout(r, 80));
  const provMenuClosedAfterSelect = !chTab.querySelector('.ch-filter-pop--left');

  // Detail header cleans raw ** from title & isolates copy-ai-thread inside ⋯
  const detailTitle = chTab.querySelector('.ch-dhead-title-txt')?.textContent?.trim() || '';
  const copyInMoreHidden = Boolean(chTab.querySelector('.ch-dhead-r .pop-menu.hidden [data-action="copy-ai-thread"]'));
  chTab.querySelector('[data-ch-action="toggle-ai-detail-more"]').click();
  const copy = chTab.querySelector('.ch-dhead-r .pop-menu [data-action="copy-ai-thread"]');
  copy.focus();
  copy.click();
  const copyFocus = chTab.ownerDocument.activeElement.dataset.chAction || "";
  const detailMoreClosedAfterCopy = Boolean(chTab.querySelector('.ch-dhead-r .pop-menu.hidden'));

  // Tool-only consecutive turns (t2, t3) collapsed into single details.ch-tool-fold--turns
  const collapsedTurnGroup = chTab.querySelector('details.ch-tool-fold--turns');
  const collapsedTurnCount = collapsedTurnGroup ? collapsedTurnGroup.querySelectorAll('article.ai-turn').length : 0;
  const collapsedTurnSummary = collapsedTurnGroup?.querySelector('.ch-tool-fold-lbl')?.textContent?.trim() || '';
  const collapsedTurnOpenByDefault = Boolean(collapsedTurnGroup && collapsedTurnGroup.hasAttribute('open'));

  // Inline tool lines in t4 collapsed into details.ch-tool-fold while prose, markdown link [thinking](url) & fenced code stay intact
  const t4El = chTab.querySelector('article.ai-turn[data-turn-id="t4"]');
  const legacyProtected = t4El?.querySelector('.ch-legacy-label')?.textContent === '旧版受限记录'
    && !t4El.querySelector('[data-ch-action="promote-ai-turn"]');
  const t4InlineFolds = t4El ? t4El.querySelectorAll('details.ch-tool-fold').length : 0;
  const t4ProseText = t4El?.querySelector('.md-prose')?.textContent?.trim() || '';
  const t4LinkHref = t4El?.querySelector('.md-prose a')?.getAttribute('href') || '';
  const t4CodeText = t4El?.querySelector('.md-prose pre code')?.textContent?.trim() || '';

  // Provenance jump focus on t4 opens inline tool fold automatically
  w.eval('STATE.aiJumpFocusEventId = "t4"; renderChannels();');
  const t4JumpFoldOpen = Boolean(chTab.querySelector('article.ai-turn[data-turn-id="t4"] details.ch-tool-fold[open]'));
  w.eval('STATE.aiJumpFocusEventId = null; renderChannels();');

  // Hover-revealed turn actions + always-visible derived pill on t1
  const t1El = chTab.querySelector('article.ai-turn[data-turn-id="t1"]');
  const t1HasHoverActs = Boolean(t1El && t1El.classList.contains('ch-hover-row') && t1El.querySelector('.ch-hover-acts [data-ch-action="promote-ai-turn"]'));
  const t1DerivedOutsideHover = Boolean(t1El && t1El.querySelector('.ai-turn-who .ch-derived-pill'));

  console.log(JSON.stringify({
    errs: w.__errs,
    railHasSeg,
    railHasProviderChipWall,
    filterBtnCount, noVisibilityMenu, canWithdrawSession, legacyProtected,
    provMenuItems,
    provMenuClosedAfterSelect,
    provQueries: w.__provQueries,
    detailTitle,
    copyInMoreHidden,
    detailMoreClosedAfterCopy, copyFocus,
    copiedLen: w.__copied.length,
    collapsedTurnCount,
    collapsedTurnSummary,
    collapsedTurnOpenByDefault,
    t4InlineFolds,
    t4ProseText,
    t4LinkHref,
    t4CodeText,
    t4JumpFoldOpen,
    t1HasHoverActs,
    t1DerivedOutsideHover,
  }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom(tmp_path, "rec273_ai_chat", script)
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"
    assert out["railHasSeg"] is False
    assert out["railHasProviderChipWall"] is False
    assert out["filterBtnCount"] == 1
    assert out["noVisibilityMenu"] is True
    assert out["canWithdrawSession"] is True
    assert out["legacyProtected"] is True
    assert any("Claude Code" in s for s in out["provMenuItems"])
    assert any("Codex" in s for s in out["provMenuItems"])
    assert out["provMenuClosedAfterSelect"] is True
    assert "codex" in out["provQueries"]
    assert out["detailTitle"] == "Refactor __init__.py channels layout cleanly"
    assert "**" not in out["detailTitle"]
    assert out["copyInMoreHidden"] is True
    assert out["detailMoreClosedAfterCopy"] is True
    assert out["copyFocus"] == "toggle-ai-detail-more"
    assert out["copiedLen"] == 1
    # Multi-line [tool_result: read_file]\n420 lines... AND [tool_result (error, exit=1)]\nTraceback... all fold cleanly!
    assert out["collapsedTurnCount"] == 3
    assert "read_file" in out["collapsedTurnSummary"]
    assert out["collapsedTurnOpenByDefault"] is False
    assert out["t4InlineFolds"] == 1
    assert "Everything looks clean now." in out["t4ProseText"]
    assert out["t4LinkHref"] == "https://example.com"
    assert "[tool_call: read_file] literal inside fence" in out["t4CodeText"]
    assert out["t4JumpFoldOpen"] is True
    assert out["t1HasHoverActs"] is True
    assert out["t1DerivedOutsideHover"] is True


def test_rec277_voice_unified_stream_and_calm_hierarchy_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#channels/voice',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.__errs = [];
    win.__copied = [];
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.navigator.clipboard = { writeText: async (v) => { win.__copied.push(String(v)); } };
    const now = Date.now();

    win.fetch = async (url) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/channels/status')) {
        return ok({
          channels: [{ source: 'voice', label: '语音记录', collector_name: 'audio', counts: { total: 2 }, is_plugin: false, category: 'core' }],
          im_sessions: [],
          doctors: { audio: { available: true } },
        });
      }
      if (u.startsWith('/api/channels/source/voice/events')) {
        return ok({
          total: 2,
          shareable: 1,
          local_only: 1,
          stats: { total_duration_seconds: 138, verified_count: 1, asr_count: 1 },
          items: [
            {
              id: 'v_asr',
              source: 'voice',
              kind: 'transcript_segment',
              title: '[语音 12-16 09:00] 产品同步会议',
              body_text: '先对齐第一阶段目标。第二阶段把语音页面合并成统一时间轴流。',
              duration_seconds: 95,
              asr_engine: 'apple-speech-transcriber',
              transcript_status: 'machine_asr',
              privacy_tier: 'shareable',
              t_start: now - 10000,
              context: { locale: 'zh-CN', audio_format: 'm4a', audio_bytes: 1200000 },
              spans: [
                { start: 0, end: 3.2, text: '先对齐第一阶段目标。' },
                { start: 3.6, end: 7.0, text: '然后整理细节。' },
                { start: 14.0, end: 18.5, text: '第二阶段把语音页面合并成统一时间轴流。' },
              ],
            },
            {
              id: 'v_human',
              source: 'voice',
              kind: 'transcript_segment',
              title: '人工校对纪要',
              body_text: '最终确认采用统一流视图。',
              duration_seconds: 43,
              asr_engine: 'manual_import',
              transcript_status: 'human_verified',
              privacy_tier: 'local_only',
              t_start: now - 20000,
              context: { raw_asr_transcript: '最终确认采用统—流视图' },
              spans: [],
            },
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

  const railHasSeg = Boolean(chTab.querySelector('.mid-head.ch-rail-head .md-seg'));
  const hasAmberChipAnywhere = Boolean(chTab.querySelector('.chip.amber'));
  const hasCtxKvBoxes = Boolean(chTab.querySelector('.ctx-kv-grid'));
  const hasMetaStrip = Boolean(chTab.querySelector('.ch-meta-strip'));
  const hasDuplicateTimelineHeader = chTab.textContent.includes('逐句时间轴');
  const paraRows = Array.from(chTab.querySelectorAll('.ch-voice-stream .ch-voice-para-row')).map((row) => ({
    ts: row.querySelector('.ch-voice-ts')?.textContent?.trim(),
    text: row.querySelector('.ch-voice-para')?.textContent?.trim(),
  }));

  // Copy plain text from ⋯ menu -> no timestamps, closes menu
  chTab.querySelector('[data-ch-action="toggle-voice-more"]').click();
  chTab.querySelector('.pop-menu [data-action="copy-raw-body"]').click();
  await new Promise((r) => setTimeout(r, 40));
  const voiceMoreClosedAfterCopy = Boolean(chTab.querySelector('.ch-dhead-r .pop-menu.hidden'));

  // Select verified item with raw_asr_transcript backup AND test _groupVoiceSpansIntoParagraphs edge cases
  chTab.querySelector('[data-action="select-raw-item"][data-event-id="v_human"]').click();
  await new Promise((r) => setTimeout(r, 60));
  const verifiedHasAsrBackup = Boolean(chTab.querySelector('.ch-asr-backup'));
  const spanEdgeParas = w._groupVoiceSpansIntoParagraphs([
    { start: null, end: NaN, text: 'Hello', speaker_slot: 'S1' },
    { start: 1.0, end: 2.0, text: 'world.', speaker_slot: 'S1' },
    { start: 2.2, end: 3.0, text: 'Speaker two replies.', speaker_slot: 'S2' },
    { start: 3.1, end: 3.5, text: '   ' },
  ]);

  console.log(JSON.stringify({
    errs: w.__errs,
    railHasSeg,
    hasAmberChipAnywhere,
    hasCtxKvBoxes,
    hasMetaStrip,
    hasDuplicateTimelineHeader,
    paraRows,
    copied: w.__copied,
    voiceMoreClosedAfterCopy,
    verifiedHasAsrBackup,
    spanEdgeParas,
  }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom(tmp_path, "rec277_voice", script)
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"
    assert out["railHasSeg"] is False
    assert out["hasAmberChipAnywhere"] is False
    assert out["hasCtxKvBoxes"] is False
    assert out["hasMetaStrip"] is True
    assert out["hasDuplicateTimelineHeader"] is False
    # 3 spans with a 7s pause split cleanly into 2 unified timestamped paragraphs
    assert len(out["paraRows"]) == 2
    assert out["paraRows"][0]["ts"] == "00:00"
    assert "先对齐第一阶段目标。然后整理细节。" in out["paraRows"][0]["text"]
    assert out["paraRows"][1]["ts"] == "00:14"
    assert "第二阶段把语音页面合并成统一时间轴流。" in out["paraRows"][1]["text"]
    assert out["copied"] == ["先对齐第一阶段目标。第二阶段把语音页面合并成统一时间轴流。"]
    assert "00:00" not in out["copied"][0]
    assert out["voiceMoreClosedAfterCopy"] is True
    assert out["verifiedHasAsrBackup"] is True
    assert len(out["spanEdgeParas"]) == 2
    assert out["spanEdgeParas"][0]["text"] == "Hello world."
    assert out["spanEdgeParas"][0]["start"] == 0
    assert out["spanEdgeParas"][1]["text"] == "Speaker two replies."


def test_rec278_calendar_calm_agenda_rows_and_isolated_delete_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#channels/calendar.local',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.__errs = [];
    win.__confirmSawMenuClosed = null;
    win.confirm = () => {
      win.__confirmSawMenuClosed = !win.document.querySelector('[data-event-id="cal_1"] .pop-menu');
      return false;
    };
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    const base = new Date(2026, 11, 16, 10, 0, 0, 0).getTime();

    win.fetch = async (url) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/channels/status')) {
        return ok({
          channels: [{ source: 'calendar.local', product_name: '日历日程', category: 'builtin_official', is_plugin: false, counts: { total: 2 } }],
          im_sessions: [],
          doctors: {},
        });
      }
      if (u.startsWith('/api/channels/source/calendar.local/events')) {
        return ok({
          total: 2,
          shareable: 1,
          local_only: 1,
          by_kind: { calendar_event: 1, reminder: 1 },
          by_sub: { Work: 1, Personal: 1 },
          items: [
            {
              id: 'cal_1',
              source: 'calendar.local',
              kind: 'calendar_event',
              title: 'Design Review',
              body_text: 'Agenda: review PR2 visual polish',
              t_start: base,
              t_end: base + 3600000,
              privacy_tier: 'shareable',
              context: { calendar: 'Work', location: '' },
            },
            {
              id: 'rem_1',
              source: 'calendar.local',
              kind: 'reminder',
              title: 'Send recap',
              body_text: 'Send recap',
              t_start: base + 7200000,
              privacy_tier: 'local_only',
              context: { list: 'Personal', location: 'Room 4B', has_due_date: true },
            },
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

  const toolbarHasSeg = Boolean(chTab.querySelector('.conn-toolbar .md-seg'));
  const toolbarHasPrivacyPop = Boolean(chTab.querySelector('.conn-toolbar [data-ch-action="toggle-cal-privacy-menu"]'));
  const restricted = chTab.querySelector('[data-event-id="rem_1"]');
  const restrictedProtected = restricted?.querySelector('.ch-legacy-label')?.textContent === '旧版受限记录'
    && !restricted.querySelector('[data-ch-action="promote-raw"]');
  const normalPromotable = Boolean(chTab.querySelector('[data-event-id="cal_1"] [data-ch-action="promote-raw"]'));
  const hasPlaceholderSubtitle = chTab.textContent.includes('Apple 日历日程') || chTab.textContent.includes('Apple 提醒事项');
  const cal1Sub = chTab.querySelector('[data-event-id="cal_1"] .feed-sub');
  const rem1Sub = chTab.querySelector('[data-event-id="rem_1"] .feed-sub')?.textContent?.trim() || '';
  const visibleDangerAtRest = chTab.querySelectorAll('.feed-row .md-btn--danger').length;

  // Opening row ⋯ menu reveals isolated delete button; cancelling delete confirm MUST still leave menu closed
  chTab.querySelector('[data-ch-action="toggle-cal-row-more"][data-event-id="cal_1"]').click();
  const deleteInRowMenu = Boolean(chTab.querySelector('[data-event-id="cal_1"] .pop-menu [data-ch-action="delete-raw"].md-btn--danger'));
  const hasCalOverflowVisibleList = Boolean(chTab.querySelector('.list.ch-cal-list'));
  chTab.querySelector('[data-event-id="cal_1"] .pop-menu [data-ch-action="delete-raw"]').click();
  const menuClosedAfterCancelDelete = !chTab.querySelector('[data-event-id="cal_1"] .pop-menu');

  // Expanding notes via 备注 button works cleanly
  chTab.querySelector('[data-ch-action="toggle-raw-expanded"][data-event-id="cal_1"]').click();
  const expandedNoteText = chTab.querySelector('.feed-expand')?.textContent?.trim() || '';

  console.log(JSON.stringify({
    errs: w.__errs,
    toolbarHasSeg,
    toolbarHasPrivacyPop, restrictedProtected, normalPromotable,
    hasPlaceholderSubtitle,
    cal1HasSub: Boolean(cal1Sub),
    rem1Sub,
    visibleDangerAtRest,
    deleteInRowMenu,
    hasCalOverflowVisibleList,
    confirmSawMenuClosed: Boolean(w.__confirmSawMenuClosed),
    menuClosedAfterCancelDelete,
    expandedNoteText,
  }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom(tmp_path, "rec278_calendar", script)
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"
    assert out["toolbarHasSeg"] is False
    assert out["toolbarHasPrivacyPop"] is False
    assert out["restrictedProtected"] is True
    assert out["normalPromotable"] is True
    assert out["hasPlaceholderSubtitle"] is False
    assert out["cal1HasSub"] is False
    assert "Room 4B" in out["rem1Sub"]
    assert out["visibleDangerAtRest"] == 0
    assert out["deleteInRowMenu"] is True
    assert out["hasCalOverflowVisibleList"] is True
    assert out["confirmSawMenuClosed"] is True
    assert out["menuClosedAfterCancelDelete"] is True
    assert "Agenda: review PR2 visual polish" in out["expandedNoteText"]
