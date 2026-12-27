"""Regression tests for Memory Panorama evidence action buttons & exact jump-source navigation.

Covers:
  1. Backend `GET /api/channels/ai_chat/sessions` resolving `focus_session_id` / `focus_event_id`
     and guaranteeing older or cross-project sessions are included beyond `limit`.
  2. Backend `GET /api/channels/ai_chat/session/{session_id}/turns` returning a centered window
     containing `focus_event_id` when its index exceeds `limit`.
  3. Backend `GET /api/channels/source/{source}/events` guaranteeing older / out-of-window
     `focus_event_id` events are included with full serialization and derived counts.
  4. Forward and reverse `/api/memory/provenance/*` endpoints preserving `session_id` on `ai_chat`
     evidence events.
  5. Static UI/CSS hygiene guards: zero `"反查衍生"` jargon, zero broken `▾`/`▴` glyphs in
     `.ma-ev-acts`, tactile monochrome `.ma-ev-btn` styling with zero hardcoded hex colors, and
     zero inline `on*` handlers.
  6. JSDOM interactive flow verification for `展开上下文`, conditional `查看关联 (N)`, and
     `打开来源` jumping directly into exact `ai_chat` sessions/turns and `voice` events.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from context_eval.workbench import _ASSETS_DIR, _render_workbench_html, create_workbench_app
from context_hub.models import (
    MemoryCurationIn,
    Privacy,
    Provenance,
    RawEventIn,
    now_ms,
)
from context_hub.store import HubStore

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _find_jsdom_node_modules() -> Path | None:
    candidates: list[Path] = [_REPO_ROOT / "extensions" / "browser" / "node_modules"]
    try:
        common = subprocess.check_output(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=str(_REPO_ROOT),
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        if common:
            common_path = Path(common)
            if not common_path.is_absolute():
                common_path = (_REPO_ROOT / common_path).resolve()
            candidates.append(common_path.parent / "extensions" / "browser" / "node_modules")
    except Exception:
        pass
    for cand in candidates:
        if (cand / "jsdom").is_dir():
            return cand
    return None


def _ingest_ai_turn(
    store: HubStore,
    *,
    source_id: str,
    session_id: str,
    turn_index: int,
    t_start: int,
    text: str,
    role: str = "user",
    project: str | None = "proj-main",
    episode_id: str | None = None,
) -> dict[str, Any]:
    return store.ingest_event(
        RawEventIn(
            source="ai_chat",
            kind="chat_turn",
            t_start=t_start,
            t_end=t_start + 500,
            actor="self" if role == "user" else "assistant",
            project=project,
            episode_id=episode_id,
            content={"title": text[:48], "text": text, "role": role},
            context={
                "session_id": session_id,
                "session_name": f"Session {session_id}",
                "provider": "codex",
                "role": role,
                "turn_index": turn_index,
            },
            provenance=Provenance(connector="test-ai-chat", source_id=source_id),
            privacy=Privacy(tier="shareable"),
        )
    )["event"]


def _ingest_raw_source_event(
    store: HubStore,
    *,
    source: str,
    kind: str,
    source_id: str,
    t_start: int,
    title: str,
    text: str,
    project: str | None = "proj-main",
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return store.ingest_event(
        RawEventIn(
            source=source,
            kind=kind,
            t_start=t_start,
            t_end=t_start + 15_000,
            actor="owner",
            project=project,
            content={"title": title, "text": text},
            context=context or {},
            provenance=Provenance(connector=f"test-{source}", source_id=source_id),
            privacy=Privacy(tier="shareable"),
        )
    )["event"]


def test_ai_chat_sessions_focus_resolves_older_session_beyond_limit_and_project(
    tmp_path: Path,
) -> None:
    store = HubStore(tmp_path)
    base = now_ms() - 10 * 86_400_000

    # Seed an older target session on a different project
    old_turn = _ingest_ai_turn(
        store,
        source_id="old-t0",
        session_id="sess-target-old",
        turn_index=0,
        t_start=base,
        text="Decided on monochrome micro-buttons for evidence footer",
        project="proj-archive",
    )
    _ingest_ai_turn(
        store,
        source_id="old-t1",
        session_id="sess-target-old",
        turn_index=1,
        t_start=base + 2_000,
        text="Acknowledged, replacing raw accent links with 24px bordered controls.",
        role="assistant",
        project="proj-archive",
    )

    # Seed 5 newer sessions that push sess-target-old past limit=3
    for i in range(5):
        _ingest_ai_turn(
            store,
            source_id=f"new-s{i}-t0",
            session_id=f"sess-new-{i}",
            turn_index=0,
            t_start=base + (i + 1) * 86_400_000,
            text=f"Newer conversation topic #{i}",
            project="proj-recent",
        )

    client = TestClient(create_workbench_app(tmp_path))

    # 1. Without focus, limit=3 returns only the 3 newest sessions
    r_plain = client.get("/api/channels/ai_chat/sessions", params={"limit": 3})
    assert r_plain.status_code == 200
    plain_ids = [s["session_id"] for s in r_plain.json()["sessions"]]
    assert "sess-target-old" not in plain_ids

    # 2. With focus_event_id, backend resolves session_id and includes it beyond limit=3
    r_by_ev = client.get(
        "/api/channels/ai_chat/sessions",
        params={"limit": 3, "focus_event_id": old_turn["id"]},
    )
    assert r_by_ev.status_code == 200
    body_ev = r_by_ev.json()
    assert body_ev["resolved_session_id"] == "sess-target-old"
    ev_ids = [s["session_id"] for s in body_ev["sessions"]]
    assert "sess-target-old" in ev_ids
    assert len(ev_ids) == len(set(ev_ids))

    # 3. With focus_session_id AND an active project filter on another project, still included
    r_by_sid = client.get(
        "/api/channels/ai_chat/sessions",
        params={
            "limit": 3,
            "project": "proj-recent",
            "focus_session_id": "sess-target-old",
        },
    )
    assert r_by_sid.status_code == 200
    body_sid = r_by_sid.json()
    assert body_sid["resolved_session_id"] == "sess-target-old"
    assert any(s["session_id"] == "sess-target-old" for s in body_sid["sessions"])


def test_ai_chat_session_turns_focus_window_beyond_limit(tmp_path: Path) -> None:
    store = HubStore(tmp_path)
    base = now_ms() - 3_600_000
    turn_ids: list[str] = []
    for idx in range(25):
        ev = _ingest_ai_turn(
            store,
            source_id=f"long-t-{idx}",
            session_id="sess-long-thread",
            turn_index=idx,
            t_start=base + idx * 1_000,
            text=f"Turn number {idx} content payload",
            role="user" if idx % 2 == 0 else "assistant",
        )
        turn_ids.append(ev["id"])

    client = TestClient(create_workbench_app(tmp_path))

    # Focus turn #20 with limit=6 -> must return centered window around turn #20
    r_mid = client.get(
        "/api/channels/ai_chat/session/sess-long-thread/turns",
        params={"limit": 6, "focus_event_id": turn_ids[20]},
    )
    assert r_mid.status_code == 200
    mid_turns = r_mid.json()["turns"]
    assert len(mid_turns) == 6
    mid_ids = [t["id"] for t in mid_turns]
    assert turn_ids[20] in mid_ids
    assert turn_ids[19] in mid_ids and turn_ids[21] in mid_ids

    # Focus final turn #24 with limit=6 -> clamps cleanly to last 6 turns
    r_tail = client.get(
        "/api/channels/ai_chat/session/sess-long-thread/turns",
        params={"limit": 6, "focus_event_id": turn_ids[24]},
    )
    assert r_tail.status_code == 200
    tail_ids = [t["id"] for t in r_tail.json()["turns"]]
    assert len(tail_ids) == 6
    assert tail_ids[-1] == turn_ids[24]

    # Focus early turn #2 with limit=6 -> returns first 6 turns starting at #0
    r_head = client.get(
        "/api/channels/ai_chat/session/sess-long-thread/turns",
        params={"limit": 6, "focus_event_id": turn_ids[2]},
    )
    assert r_head.status_code == 200
    head_ids = [t["id"] for t in r_head.json()["turns"]]
    assert head_ids == turn_ids[:6]


def test_source_raw_events_focus_event_beyond_limit_and_days(tmp_path: Path) -> None:
    store = HubStore(tmp_path)
    now = now_ms()
    old_ts = now - 20 * 86_400_000

    old_voice = _ingest_raw_source_event(
        store,
        source="voice",
        kind="transcript_segment",
        source_id="voice-old-1",
        t_start=old_ts,
        title="Older walk-and-talk memo",
        text="We should verify jump-source directly lands on older voice recordings.",
        project="proj-archive",
        context={"asr_engine": "sensevoice-small", "duration_seconds": 42.0},
    )
    for i in range(5):
        _ingest_raw_source_event(
            store,
            source="voice",
            kind="transcript_segment",
            source_id=f"voice-new-{i}",
            t_start=now - (5 - i) * 60_000,
            title=f"Recent memo {i}",
            text=f"Recent voice recording #{i}",
            project="proj-recent",
            context={"asr_engine": "sensevoice-small", "duration_seconds": 15.0},
        )

    old_browser = _ingest_raw_source_event(
        store,
        source="browser",
        kind="page_read",
        source_id="browser-old-1",
        t_start=old_ts,
        title="Archived spec page",
        text="Deep link specification details for older pages.",
        project="proj-archive",
        context={"domain": "docs.example.test", "browser": "Chrome"},
    )
    for i in range(3):
        _ingest_raw_source_event(
            store,
            source="browser",
            kind="page_visit",
            source_id=f"browser-new-{i}",
            t_start=now - (3 - i) * 60_000,
            title=f"Recent page {i}",
            text=f"Recent browse #{i}",
            project="proj-recent",
            context={"domain": "recent.example.test", "browser": "Chrome"},
        )

    client = TestClient(create_workbench_app(tmp_path))

    # Voice: older event outside limit=3 and outside project=proj-recent is returned
    r_v = client.get(
        "/api/channels/source/voice/events",
        params={"limit": 3, "project": "proj-recent", "focus_event_id": old_voice["id"]},
    )
    assert r_v.status_code == 200
    v_items = r_v.json()["items"]
    v_match = next((x for x in v_items if x["id"] == old_voice["id"]), None)
    assert v_match is not None
    assert v_match["title"] == "Older walk-and-talk memo"
    assert v_match["transcript_status"] == "machine_asr"

    # Browser: 20-day-old event outside days=7 and limit=2 is returned
    r_b = client.get(
        "/api/channels/source/browser/events",
        params={"limit": 2, "days": 7, "focus_event_id": old_browser["id"]},
    )
    assert r_b.status_code == 200
    b_items = r_b.json()["items"]
    b_match = next((x for x in b_items if x["id"] == old_browser["id"]), None)
    assert b_match is not None
    assert b_match["domain"] == "docs.example.test"


def test_provenance_includes_session_id_for_ai_chat_evidence(tmp_path: Path) -> None:
    store = HubStore(tmp_path)
    base = now_ms() - 600_000
    ep_id = "ep_prov_sid_01"

    ev = _ingest_ai_turn(
        store,
        source_id="prov-t0",
        session_id="sess-prov-42",
        turn_index=0,
        t_start=base,
        text="Always include session_id on evidence links so jump-source hits the exact thread.",
        episode_id=ep_id,
    )
    mem = store.save_manual_memory(
        MemoryCurationIn(
            kind="preference",
            title="Evidence jump target policy",
            body="Opening source evidence must land directly on the cited session and turn.",
            project="proj-main",
            scope="project",
            evidence_ids=[ev["id"]],
        )
    )
    mem_id = mem["id"]

    client = TestClient(create_workbench_app(tmp_path))

    # Forward provenance includes session_id on the evidence event
    r_fwd = client.get(f"/api/memory/provenance/{mem_id}", params={"target_kind": "memory"})
    assert r_fwd.status_code == 200
    ev_groups = r_fwd.json()["evidence_groups"]
    assert ev_groups and ev_groups[0]["events"]
    assert ev_groups[0]["events"][0]["session_id"] == "sess-prov-42"

    # Reverse provenance includes session_id on target
    r_rev = client.get(f"/api/memory/provenance/{ev['id']}", params={"target_kind": "raw"})
    assert r_rev.status_code == 200
    assert r_rev.json()["target"]["session_id"] == "sess-prov-42"


def test_evidence_action_buttons_static_and_css_guards() -> None:
    atlas_js = (_ASSETS_DIR / "memory_atlas.js").read_text(encoding="utf-8")
    core_js = (_ASSETS_DIR / "core.js").read_text(encoding="utf-8")
    channels_js = (_ASSETS_DIR / "channels.js").read_text(encoding="utf-8")
    css = (_ASSETS_DIR / "workbench.css").read_text(encoding="utf-8")

    # Zero dead-end jargon or inline DOM handlers
    assert "反查衍生" not in atlas_js
    assert not re.search(r"\bon(?:click|change|input|keydown|keyup)\s*=", atlas_js, re.IGNORECASE)

    # Evidence action bar uses tactile monochrome .ma-ev-btn + crisp SVG icons, zero broken ▾/▴ glyphs
    acts_match = re.search(r'<div class="ma-ev-acts">([\s\S]*?)</div>', atlas_js)
    assert acts_match is not None
    acts_block = acts_match.group(1)
    assert "ma-ev-btn" in acts_block
    assert "ma-link-subtle" not in acts_block
    assert "▾" not in acts_block and "▴" not in acts_block and "→" not in acts_block
    assert 'data-session-id="${esc(ev.session_id || "")}"' in acts_block
    assert 'data-session-id="${esc(rawSessionId)}"' in atlas_js

    # Core jump-source wiring & channels focus query wiring
    assert "pendingJumpSessionId" in core_js
    assert "focus_session_id" in channels_js
    assert "focus_event_id" in channels_js
    assert "is-jump-focus" in channels_js

    # CSS rules exist, balanced braces, and zero hardcoded hex colors in added rules
    assert css.count("{") == css.count("}")
    for selector in (
        ".ma-ev-btn {",
        ".ma-ev-btn.is-open {",
        ".ma-ev-ico {",
        ".ai-turn.is-jump-focus {",
        ".mid-item.is-jump-focus {",
        ".feed-row.is-jump-focus {",
    ):
        assert selector in css, f"Missing CSS rule: {selector}"

    ev_btn_start = css.index(".ma-ev-btn {")
    ev_btn_end = css.index(".ma-ev-title {")
    ev_btn_css = css[ev_btn_start:ev_btn_end]
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", ev_btn_css), "Hardcoded hex color in .ma-ev-btn CSS"

    jump_css_match = re.search(
        r"\.ai-turn\.is-jump-focus \{[\s\S]*?@keyframes rmJumpFocusPulse \{[\s\S]*?\}\s*\}",
        css,
    )
    assert jump_css_match is not None
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", jump_css_match.group(0)), (
        "Hardcoded hex color in .is-jump-focus CSS"
    )


def test_evidence_actions_jsdom_ui_behavior_and_jump_source(tmp_path: Path) -> None:
    node_bin = shutil.which("node")
    jsdom_dir = _find_jsdom_node_modules()
    assert node_bin, "node binary required for JSDOM test"
    assert jsdom_dir is not None, "jsdom package required under extensions/browser/node_modules"

    wb_html = _render_workbench_html()
    payload_path = tmp_path / "ev_actions_payload.json"
    payload_path.write_text(json.dumps({"html": wb_html}), encoding="utf-8")

    dom_script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const data = JSON.parse(fs.readFileSync(process.argv[1], 'utf-8'));

const fetchCalls = [];
const scrolledTargets = [];
const now = Date.now();

const dom = new JSDOM(data.html, {
  url: 'http://127.0.0.1:8765/#memory',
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
    win.HTMLElement.prototype.scrollIntoView = function() {
      scrolledTargets.push(this.dataset.turnId || this.dataset.eventId || this.dataset.sessionId || this.className);
    };
    win.fetch = async (url) => {
      const u = String(url);
      fetchCalls.push(u);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/channels/status')) {
        return ok({
          channels: [
            { source: 'ai_chat', product_name: 'AI 对话', counts: { total: 4, shareable: 4, local_only: 0 } },
            { source: 'voice', product_name: '语音记录', counts: { total: 2, shareable: 2, local_only: 0 } },
          ],
          im_sessions: [],
          doctors: {},
        });
      }
      if (u.startsWith('/api/v2/md-memory/index')) return { ok: true, status: 200, json: async () => ({ enabled: false }) };
      if (u.startsWith('/api/memory/atlas')) {
        return ok({
          user_profile: { static_traits: [], dynamic_focus: [] },
          project_profiles: { 'proj-main': { summary: 'Main project' } },
          memories: [
            {
              id: 'mem_ev_test',
              kind: 'preference',
              title: 'Evidence jump precision',
              body: 'Clicking open source must land on the exact session and turn.',
              project: 'proj-main',
              scope: 'project',
              privacy_tier: 'shareable',
              evidence_count: 2,
              updated_at: now - 10000,
              evidence_sources: ['ai_chat', 'voice'],
            },
          ],
          decisions: [],
          summary: { active_memories: 1, active_decisions: 0 },
        });
      }
      if (u.startsWith('/api/memory/provenance/mem_ev_test')) {
        return ok({
          target: { id: 'mem_ev_test', artifact_type: 'memory', kind: 'preference', title: 'Evidence jump precision', body: 'Body' },
          evidence_groups: [
            {
              episode_id: 'ep_1',
              title: 'Evidence action polish',
              primary_source: 'ai_chat',
              t_start: now - 300000,
              t_end: now - 200000,
              events: [
                {
                  raw_id: 'ev_chat_target',
                  source: 'ai_chat',
                  source_label: 'AI 对话',
                  session_id: 'sess_older_99',
                  actor: 'self',
                  snippet: 'Please jump straight into sess_older_99 turn #2.',
                  t_start: now - 250000,
                  shared_by_count: 0,
                  exchange_window: [
                    { raw_id: 'ev_chat_prev', role: 'prev_context', actor: 'assistant', quote: 'Earlier question in thread' },
                    { raw_id: 'ev_chat_target', role: 'cited', actor: 'self', quote: 'Please jump straight into sess_older_99 turn #2.' },
                  ],
                },
                {
                  raw_id: 'ev_voice_target',
                  source: 'voice',
                  source_label: '语音记录',
                  actor: 'owner',
                  snippet: 'Voice memo confirming jump-source selects exact voice item.',
                  t_start: now - 220000,
                  shared_by_count: 2,
                  exchange_window: [],
                },
              ],
            },
          ],
          shared_artifacts: [],
        });
      }
      if (u.startsWith('/api/channels/ai_chat/sessions')) {
        return ok({
          total_sessions: 2,
          total_turns: 4,
          by_provider: { codex: 2 },
          resolved_session_id: 'sess_older_99',
          sessions: [
            { session_id: 'sess_latest_01', provider: 'codex', project: 'proj-main', title: 'Latest chat', preview: 'Newest', turn_count: 2, user_turns: 1, shareable_count: 2, local_only_count: 0, privacy_tier: 'shareable', last_t_start: now - 1000 },
            { session_id: 'sess_older_99', provider: 'codex', project: 'proj-main', title: 'Older cited chat', preview: 'Please jump straight', turn_count: 2, user_turns: 1, shareable_count: 2, local_only_count: 0, privacy_tier: 'shareable', last_t_start: now - 250000 },
          ],
        });
      }
      if (u.startsWith('/api/channels/ai_chat/session/sess_older_99/turns')) {
        return ok({
          session_id: 'sess_older_99',
          total_turns: 2,
          turns: [
            { id: 'ev_chat_prev', role: 'assistant', actor: 'assistant', provider: 'codex', turn_index: 0, t_start: now - 260000, privacy_tier: 'shareable', body_text: 'Earlier question in thread' },
            { id: 'ev_chat_target', role: 'user', actor: 'self', provider: 'codex', turn_index: 1, t_start: now - 250000, privacy_tier: 'shareable', body_text: 'Please jump straight into sess_older_99 turn #2.' },
          ],
        });
      }
      if (u.startsWith('/api/channels/source/voice/events')) {
        return ok({
          source: 'voice',
          total: 2,
          shareable: 2,
          local_only: 0,
          by_kind: { transcript_segment: 2 },
          by_sub: {},
          stats: { total_duration_seconds: 60, verified_count: 0, asr_count: 2 },
          items: [
            { id: 'ev_voice_latest', source: 'voice', kind: 'transcript_segment', title: 'Latest voice', body_text: 'Most recent voice memo', privacy_tier: 'shareable', t_start: now - 5000, context: {} },
            { id: 'ev_voice_target', source: 'voice', kind: 'transcript_segment', title: 'Older cited voice', body_text: 'Voice memo confirming jump-source selects exact voice item.', privacy_tier: 'shareable', t_start: now - 220000, context: {} },
          ],
        });
      }
      return ok({ items: [], summary: {}, projects: [], clients: [], plugins: [], batches: [], runs: [] });
    };
  },
});

(async () => {
  const w = dom.window;
  const doc = w.document;
  const tick = (ms = 60) => new Promise((r) => setTimeout(r, ms));
  await tick(200);

  const memTab = doc.getElementById('tab-memory');
  memTab.querySelector('[data-ma-action="set-lens"][data-value="projects"]')?.click();
  await tick(100);
  memTab.querySelector('[data-ma-action="toggle-evidence"][data-item-id="mem_ev_test"]')?.click();
  await tick(80);

  const quotes = memTab.querySelectorAll('.ma-ev-quote');
  if (quotes.length !== 2) throw new Error('Expected 2 evidence quotes, got ' + quotes.length);

  // First quote (shared_by_count=0): MUST NOT render inspect-raw or 反查衍生
  const q0 = quotes[0];
  if (q0.querySelector('[data-ma-action="inspect-raw"]')) {
    throw new Error('Must hide inspect-raw button when shared_by_count === 0');
  }
  if (memTab.innerHTML.includes('反查衍生')) {
    throw new Error('Dead-end jargon 反查衍生 must not appear');
  }
  const winBtn = q0.querySelector('.ma-ev-btn[data-ma-action="toggle-window"]');
  if (!winBtn || winBtn.textContent.includes('▾')) {
    throw new Error('Expected monochrome .ma-ev-btn toggle-window without unicode ▾');
  }

  // Toggle context window open and closed cleanly
  winBtn.click();
  await tick(30);
  const winBtnOpen = memTab.querySelector('.ma-ev-btn[data-ma-action="toggle-window"][data-raw-id="ev_chat_target"]');
  if (!winBtnOpen.classList.contains('is-open') || !memTab.querySelector('.ma-exchange .ma-turn.is-cited')) {
    throw new Error('Context window did not open cleanly with .is-open and .ma-turn.is-cited');
  }
  winBtnOpen.click();
  await tick(30);
  if (memTab.querySelector('.ma-exchange')) {
    throw new Error('Context window did not collapse on second click');
  }

  // Second quote (shared_by_count=2): MUST render 查看关联 (2) with .ma-ev-btn
  const q1 = memTab.querySelectorAll('.ma-ev-quote')[1];
  const assocBtn = q1.querySelector('.ma-ev-btn[data-ma-action="inspect-raw"]');
  if (!assocBtn || !assocBtn.textContent.includes('查看关联 (2)')) {
    throw new Error('Expected 查看关联 (2) button when shared_by_count === 2');
  }

  // Jump to AI chat source -> verify exact session & turn highlight + query params
  const jumpChatBtn = memTab.querySelector('.ma-ev-btn[data-action="jump-source"][data-event-id="ev_chat_target"]');
  if (!jumpChatBtn || jumpChatBtn.dataset.sessionId !== 'sess_older_99') {
    throw new Error('Missing data-session-id on ai_chat jump-source button');
  }
  jumpChatBtn.click();
  await tick(150);

  if (w.eval('STATE.tab') !== 'channels' || w.eval('STATE.selectedChannel') !== 'ai_chat') {
    throw new Error('Did not switch to channels/ai_chat');
  }
  if (w.eval('STATE.aiSelectedSessionId') !== 'sess_older_99') {
    throw new Error('Did not select sess_older_99, got ' + w.eval('STATE.aiSelectedSessionId'));
  }
  const focusedTurn = doc.querySelector('#tab-channels .ai-turn[data-turn-id="ev_chat_target"].is-jump-focus');
  if (!focusedTurn) {
    throw new Error('Expected [data-turn-id="ev_chat_target"].is-jump-focus highlight');
  }
  if (w.eval('STATE.pendingJumpSource') !== null) {
    throw new Error('STATE.pendingJumpSource was not cleared after ai_chat jump');
  }
  const sawSessFocus = fetchCalls.some((u) => u.includes('/api/channels/ai_chat/sessions') && u.includes('focus_session_id=sess_older_99') && u.includes('focus_event_id=ev_chat_target'));
  const sawTurnFocus = fetchCalls.some((u) => u.includes('/api/channels/ai_chat/session/sess_older_99/turns') && u.includes('focus_event_id=ev_chat_target'));
  if (!sawSessFocus || !sawTurnFocus) {
    throw new Error('Expected focus params in ai_chat fetches, got: ' + JSON.stringify(fetchCalls));
  }

  // Switch back to #memory and jump to voice source -> verify exact voice event selected & highlighted
  w.eval('switchTab("memory")');
  await tick(100);
  const jumpVoiceBtn = memTab.querySelector('.ma-ev-btn[data-action="jump-source"][data-event-id="ev_voice_target"]');
  if (!jumpVoiceBtn) throw new Error('Voice jump-source button not found');
  jumpVoiceBtn.click();
  await tick(150);

  if (w.eval('STATE.tab') !== 'channels' || w.eval('STATE.selectedChannel') !== 'voice') {
    throw new Error('Did not switch to channels/voice');
  }
  if (w.eval('STATE.rawStreamSelectedId') !== 'ev_voice_target') {
    throw new Error('Did not preserve/select ev_voice_target, got ' + w.eval('STATE.rawStreamSelectedId'));
  }
  const focusedVoiceRow = doc.querySelector('#tab-channels .mid-item.on.is-jump-focus[data-event-id="ev_voice_target"]');
  if (!focusedVoiceRow) {
    throw new Error('Expected .mid-item.on.is-jump-focus[data-event-id="ev_voice_target"]');
  }
  if (!doc.getElementById('tab-channels').textContent.includes('Older cited voice')) {
    throw new Error('Right detail pane did not render the selected voice item');
  }
  const sawVoiceFocus = fetchCalls.some((u) => u.includes('/api/channels/source/voice/events') && u.includes('focus_event_id=ev_voice_target'));
  if (!sawVoiceFocus) {
    throw new Error('Expected focus_event_id=ev_voice_target in voice fetch');
  }
  if (w.__errs.length) {
    throw new Error('JSDOM runtime errors: ' + JSON.stringify(w.__errs));
  }
  console.log(JSON.stringify({ ok: true, scrolledTargets }));
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""

    env = dict(os.environ)
    env["NODE_PATH"] = str(jsdom_dir)
    proc = subprocess.run(
        [node_bin, "-e", dom_script, str(payload_path)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30.0,
    )
    assert proc.returncode == 0, f"JSDOM test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    summary = json.loads(proc.stdout.strip().splitlines()[-1])
    assert summary["ok"] is True
    assert "ev_chat_target" in summary["scrolledTargets"]
    assert "ev_voice_target" in summary["scrolledTargets"]


def test_memory_header_action_bar_and_overflow_menu_static_css_guards() -> None:
    atlas_js = (_ASSETS_DIR / "memory_atlas.js").read_text(encoding="utf-8")
    channels_js = (_ASSETS_DIR / "channels.js").read_text(encoding="utf-8")
    css = (_ASSETS_DIR / "workbench.css").read_text(encoding="utf-8")

    # No legacy oval pill wrapper/button inside overflow menu
    assert "ma-pop-danger-wrap" not in atlas_js
    assert "ma-pop-full-btn" not in atlas_js
    assert ".ma-pop-danger-wrap" not in css
    assert ".ma-pop-full-btn" not in css

    # Crisp SVG trigger instead of unicode ellipsis; iconized left-aligned menu rows
    assert "_MA_SVG.moreDots" in atlas_js
    assert ">⋯</button>" not in atlas_js
    assert 'class="pop-item md-btn--danger ma-pop-danger-item" role="menuitem" data-ma-action="archive-item"' in atlas_js
    assert 'class="pop-item ma-pop-restore-item" role="menuitem" data-ma-action="wake-item"' in atlas_js
    assert "_copyTextExecFallback" in channels_js
    assert 'execCommand("copy")' in channels_js
    assert not re.search(r"\bon(?:click|change|input|keydown|keyup)\s*=", atlas_js, re.IGNORECASE)

    # Scoped CSS rules exist & contain zero hardcoded hex colors
    assert css.count("{") == css.count("}")
    for selector in (
        ".ma-more-btn.is-open {",
        ".ma-more-pop .pop-item {",
        ".ma-more-pop .ma-pop-danger-item {",
        ".ma-more-pop .ma-pop-restore-item {",
        ".mv2-redact-toggle {",
    ):
        assert selector in css, f"Missing CSS rule: {selector}"

    more_start = css.index(".ma-more-btn {")
    more_end = css.index(".ma-detail-scroll {")
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", css[more_start:more_end]), (
        "Hardcoded hex color in .ma-more-btn / .ma-more-pop CSS"
    )

    assert ".mv2-priv-toggle" not in css
    assert "toggle-privacy" not in atlas_js
    priv_start = css.index(".mv2-util-btn {")
    priv_end = css.index(".mv2-redact-toggle {")
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", css[priv_start:priv_end]), (
        "Hardcoded hex color in .mv2-util-btn CSS"
    )


def test_memory_header_and_overflow_menu_jsdom_actions(tmp_path: Path) -> None:
    node_bin = shutil.which("node")
    jsdom_dir = _find_jsdom_node_modules()
    assert node_bin, "node binary required for JSDOM test"
    assert jsdom_dir is not None, "jsdom package required under extensions/browser/node_modules"

    wb_html = _render_workbench_html()
    payload_path = tmp_path / "header_menu_payload.json"
    payload_path.write_text(json.dumps({"html": wb_html}), encoding="utf-8")

    dom_script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const data = JSON.parse(fs.readFileSync(process.argv[1], 'utf-8'));

const now = Date.now();
const postCalls = [];
let execCopyCount = 0;
let copiedFallbackText = '';
let currentPrivacy = 'shareable';

const dom = new JSDOM(data.html, {
  url: 'http://127.0.0.1:8765/#memory',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.__errs = [];
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    // Simulate WKWebView / restricted environment where navigator.clipboard.writeText rejects
    win.navigator.clipboard = {
      writeText: () => Promise.reject(new Error('NotAllowedError')),
    };
    win.document.execCommand = (cmd) => {
      if (cmd === 'copy') {
        execCopyCount += 1;
        const active = win.document.activeElement;
        copiedFallbackText = active && typeof active.value === 'string' ? active.value : '';
        return true;
      }
      return false;
    };
    win.fetch = async (url, init) => {
      const u = String(url);
      const method = (init && init.method) || 'GET';
      const body = init && init.body ? JSON.parse(init.body) : null;
      if (method === 'POST') postCalls.push({ url: u, body });
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u === '/api/timeline/memory/annotate' && body) {
        currentPrivacy = body.privacy_tier || currentPrivacy;
        return ok({ ok: true });
      }
      if (u === '/api/timeline/memory/feedback') {
        return ok({ ok: true });
      }
      if (u.startsWith('/api/v2/md-memory/index')) return { ok: true, status: 200, json: async () => ({ enabled: false }) };
      if (u.startsWith('/api/memory/atlas')) {
        return ok({
          user_profile: { static_traits: [], dynamic_focus: [] },
          project_profiles: { 'proj-main': { summary: 'Main project' } },
          memories: [
            {
              id: 'mem_hdr_1',
              kind: 'preference',
              title: 'Header menu test memory',
              body: 'Body text for copy and feedback checks.',
              project: 'proj-main',
              scope: 'project',
              privacy_tier: currentPrivacy,
              trust_level: 'user_direct',
              evidence_count: 0,
              updated_at: now - 5000,
              evidence_sources: [],
            },
          ],
          decisions: [],
          summary: { active_memories: 1, active_decisions: 0 },
        });
      }
      if (u.startsWith('/api/memory/provenance/')) {
        return ok({ target: { id: 'mem_hdr_1' }, evidence_groups: [], shared_artifacts: [] });
      }
      return ok({ items: [], channels: [], im_sessions: [], doctors: {}, summary: {}, projects: [], clients: [], plugins: [] });
    };
  },
});

(async () => {
  const w = dom.window;
  const doc = w.document;
  const tick = (ms = 60) => new Promise((r) => setTimeout(r, ms));
  await tick(200);

  const memTab = doc.getElementById('tab-memory');
  memTab.querySelector('[data-ma-action="set-lens"][data-value="projects"]')?.click();
  await tick(100);

  // 1. Open overflow menu & verify left-aligned .pop-item rows + iconized SVG + non-pill danger 归档
  const moreBtn = memTab.querySelector('[data-ma-action="toggle-more-menu"]');
  if (!moreBtn || !moreBtn.querySelector('svg.ma-more-ico')) {
    throw new Error('Expected .ma-more-btn with inline SVG .ma-more-ico');
  }
  moreBtn.click();
  await tick(30);

  const moreBtnOpen = memTab.querySelector('[data-ma-action="toggle-more-menu"]');
  if (!moreBtnOpen || !moreBtnOpen.classList.contains('is-open')) {
    throw new Error('Expected .ma-more-btn.is-open when menu is open');
  }
  const pop = memTab.querySelector('.ma-more-pop');
  if (!pop) throw new Error('Expected .ma-more-pop to open');
  const menuItems = Array.from(pop.querySelectorAll('[role="menuitem"]'));
  if (menuItems.length < 3) throw new Error('Expected >=3 menuitem rows, got ' + menuItems.length);
  for (const item of menuItems) {
    if (!item.classList.contains('pop-item')) {
      throw new Error('Every menuitem must use .pop-item: ' + item.outerHTML);
    }
    if (!item.querySelector('svg.ma-pop-ico')) {
      throw new Error('Every menuitem must include svg.ma-pop-ico: ' + item.outerHTML);
    }
  }
  const archiveBtn = pop.querySelector('[data-ma-action="archive-item"]');
  if (
    !archiveBtn
    || !archiveBtn.classList.contains('md-btn--danger')
    || !archiveBtn.classList.contains('ma-pop-danger-item')
    || archiveBtn.classList.contains('ma-pop-full-btn')
    || archiveBtn.classList.contains('md-btn')
    || pop.querySelector('.ma-pop-danger-wrap')
  ) {
    throw new Error('Archive menuitem must be a left-aligned .pop-item.md-btn--danger.ma-pop-danger-item without oval pill wrapper');
  }

  // 2. Click 复制给 AI -> clipboard rejects -> execCommand('copy') fallback succeeds + closes menu + zero leaked textarea
  pop.querySelector('[data-ma-action="copy-artifact"]').click();
  await tick(60);
  if (memTab.querySelector('.ma-more-pop')) {
    throw new Error('Menu did not close after copy-artifact');
  }
  if (execCopyCount !== 1 || !copiedFallbackText.includes('Header menu test memory')) {
    throw new Error('Expected copyTextVal execCommand fallback with memory content, got count=' + execCopyCount + ' text=' + copiedFallbackText);
  }
  if (doc.querySelectorAll('body > textarea').length !== 0) {
    throw new Error('Temporary copy textarea was not removed from DOM');
  }

  // 3. Click 批注或标记过时 -> opens inline feedback panel and focuses #ma_fb_note
  memTab.querySelector('[data-ma-action="toggle-more-menu"]').click();
  await tick(30);
  memTab.querySelector('.ma-more-pop [data-ma-action="toggle-feedback-box"]').click();
  await tick(60);
  const fbInput = doc.getElementById('ma_fb_note');
  if (!fbInput || doc.activeElement !== fbInput) {
    throw new Error('Expected #ma_fb_note to open and receive focus');
  }

  // The history filter is read-only. No record should expose a second sharing grant.
  if (memTab.querySelector('[data-ma-action="toggle-privacy"], .mv2-priv-toggle')) {
    throw new Error('Unexpected per-item sharing toggle');
  }

  // 5. Click 归档 -> closes menu immediately and posts feedback verdict=noise
  memTab.querySelector('[data-ma-action="toggle-more-menu"]').click();
  await tick(30);
  memTab.querySelector('.ma-more-pop [data-ma-action="archive-item"]').click();
  if (memTab.querySelector('.ma-more-pop')) {
    throw new Error('Expected menu to close immediately on archive-item click');
  }
  await tick(100);

  const sawAnnotateOff = postCalls.some((c) => c.url === '/api/timeline/memory/annotate' && c.body?.privacy_tier === 'local_only');
  const sawAnnotateOn = postCalls.some((c) => c.url === '/api/timeline/memory/annotate' && c.body?.privacy_tier === 'shareable');
  const sawArchive = postCalls.some((c) => c.url === '/api/timeline/memory/feedback' && c.body?.verdict === 'noise');
  if (sawAnnotateOff || sawAnnotateOn || !sawArchive) {
    throw new Error('Missing expected POST calls: ' + JSON.stringify(postCalls));
  }
  if (w.__errs.length) {
    throw new Error('JSDOM runtime errors: ' + JSON.stringify(w.__errs));
  }
  console.log(JSON.stringify({ ok: true, execCopyCount, postCount: postCalls.length }));
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""

    env = dict(os.environ)
    env["NODE_PATH"] = str(jsdom_dir)
    proc = subprocess.run(
        [node_bin, "-e", dom_script, str(payload_path)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30.0,
    )
    assert proc.returncode == 0, f"JSDOM test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    summary = json.loads(proc.stdout.strip().splitlines()[-1])
    assert summary["ok"] is True
    assert summary["execCopyCount"] == 1


def test_memory_atlas_and_graph_audit_fixes_jsdom(tmp_path: Path) -> None:
    """Verify Track B Memory & Graph audit fixes: SVG preservation on click/dblclick, 422 array error formatting,
    superseded 查看新版 → routing, legend classes, actor/project humanization, search clear, History single search,
    Edit mode privacy hiding, procedure badge dedupe, annotated feedback, mixed-source evidence toggle, and narrow/Flow fit."""
    node_bin = shutil.which("node")
    jsdom_dir = _find_jsdom_node_modules()
    assert node_bin, "node binary required for JSDOM test"
    assert jsdom_dir is not None, "jsdom package required under extensions/browser/node_modules"

    wb_html = _render_workbench_html()
    payload_path = tmp_path / "audit_memory_fixes_payload.json"
    payload_path.write_text(json.dumps({"html": wb_html}), encoding="utf-8")

    dom_script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const data = JSON.parse(fs.readFileSync(process.argv[1], 'utf-8'));

const now = Date.now();
const toasts = [];
const postCalls = [];

const dom = new JSDOM(data.html, {
  url: 'http://127.0.0.1:8765/#memory',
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
    win.fetch = async (url, init) => {
      const u = String(url);
      const method = (init && init.method) || 'GET';
      const body = init && init.body ? JSON.parse(init.body) : null;
      if (method === 'POST') postCalls.push({ url: u, body });
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });

      if (u === '/api/timeline/memory/annotate') {
        return {
          ok: false,
          status: 422,
          json: async () => ({ detail: [{ loc: ['body', 'kind'], msg: 'Input should be valid kind' }] }),
        };
      }
      if (u === '/api/timeline/memory/feedback') {
        return ok({ ok: true });
      }
      if (u.startsWith('/api/v2/md-memory/index')) return { ok: true, status: 200, json: async () => ({ enabled: false }) };
      if (u.startsWith('/api/memory/atlas')) {
        const sp = new win.URLSearchParams(u.split('?')[1] || '');
        const q = (sp.get('q') || '').trim();
        const mems = q === 'nomatchxyz' ? [] : [
          {
            id: 'mem_proc_1',
            kind: 'procedure',
            title: 'Always verify both themes',
            body: 'Check light and dark mode before shipping.',
            project: null,
            scope: 'global',
            privacy_tier: 'shareable',
            trust_level: 'user_direct',
            procedural: true,
            evidence_count: 2,
            evidence_sources: ['ai_chat', 'voice'],
            updated_at: now - 5000,
          },
        ];
        const decs = q === 'nomatchxyz' ? [] : [
          {
            id: 'dec_new_2',
            topic: 'Hybrid search recall',
            statement: 'Use BM25 + semantic RRF.',
            project: 'atlas-engine',
            scope: 'project',
            status: 'active',
            privacy_tier: 'shareable',
            evidence_count: 1,
            updated_at: now - 2000,
          },
          {
            id: 'dec_old_1',
            topic: 'Hybrid search recall',
            statement: 'FTS5 only.',
            project: 'atlas-engine',
            scope: 'project',
            status: 'superseded',
            superseded_by: 'dec_new_2',
            privacy_tier: 'shareable',
            evidence_count: 1,
            updated_at: now - 90000,
          },
        ];
        return ok({
          user_profile: {
            static_traits: ['Calm visual craft'],
            dynamic_focus: [{ project: 'atlas-engine', text: 'Polish search ranking' }],
          },
          project_profiles: {
            'atlas-engine': { project: 'atlas-engine', display_name: 'Atlas 核心引擎', summary: 'Core' },
          },
          memories: mems,
          decisions: decs,
          summary: { active_memories: mems.length, active_decisions: decs.filter((d) => d.status === 'active').length },
        });
      }
      if (u.startsWith('/api/memory/provenance/mem_proc_1')) {
        return ok({
          target: { id: 'mem_proc_1', artifact_type: 'memory', kind: 'procedure', title: 'Always verify both themes', body: 'Check light and dark mode.' },
          evidence_groups: [
            {
              episode_id: 'ep_mix',
              title: 'Voice verification memo',
              primary_source: 'voice',
              t_start: now - 30000,
              events: [
                {
                  raw_id: 'ev_v1',
                  source: 'voice',
                  source_label: '语音记录',
                  actor: 'self',
                  title: 'Voice verification memo',
                  snippet: 'Check both themes before merge.',
                  t_start: now - 30000,
                  shared_by_count: 1,
                  exchange_window: [
                    { raw_id: 'ev_v0', role: 'prev_context', actor: 'assistant', quote: 'Should we check dark mode?' },
                    { raw_id: 'ev_v1', role: 'cited', actor: 'self', quote: 'Check both themes before merge.' },
                  ],
                },
              ],
            },
          ],
          shared_artifacts: [],
        });
      }
      if (u.startsWith('/api/memory/provenance/ev_v1')) {
        return ok({
          target: { id: 'ev_v1', source: 'voice', source_label: '语音记录', title: 'Voice verification memo', body_preview: 'Check both themes.' },
          episode: { episode_id: 'ep_mix', title: 'Voice verification memo' },
          derived_memories: [
            { id: 'mem_proc_1', kind: 'procedure', title: 'Always verify both themes', project: 'atlas-engine' },
          ],
          derived_decisions: [],
          exchange_window: [
            { raw_id: 'ev_v0', role: 'prev_context', actor: 'assistant', quote: 'Prev' },
            { raw_id: 'ev_v1', role: 'cited', actor: 'self', quote: 'Cited' },
          ],
        });
      }
      if (u.startsWith('/api/memory/graph')) {
        const sp = new win.URLSearchParams(u.split('?')[1] || '');
        const mode = sp.get('mode') || 'flow';
        const focusId = sp.get('focus_id') || null;
        return ok({
          mode,
          focus_id: focusId,
          nodes: [
            { id: 'ep_mix', node_kind: 'episode', column: 0, label: 'Voice verification memo', sublabel: '语音记录 · 1 条原文' },
            { id: 'ev_v1', node_kind: 'raw', column: 1, label: 'Check both themes', sublabel: '语音记录 · self', kind: 'voice' },
            { id: 'mem_proc_1', node_kind: 'memory', column: 2, label: 'Always verify both themes', sublabel: '规则 · atlas-engine', kind: 'procedure', project: 'atlas-engine', is_focus: focusId === 'mem_proc_1' },
            { id: 'dec_new_2', node_kind: 'decision', column: mode === 'ego' ? 3 : 2, label: 'Hybrid search recall', sublabel: '决策 · atlas-engine', kind: 'decision', project: 'atlas-engine', is_focus: focusId === 'dec_new_2' },
          ],
          edges: [
            { id: 'e1', src: 'ev_v1', dst: 'ep_mix', edge_kind: 'in_episode' },
            { id: 'e2', src: 'mem_proc_1', dst: 'ev_v1', edge_kind: 'grounded_by' },
            { id: 'e3', src: 'dec_new_2', dst: 'ev_v1', edge_kind: 'grounded_by' },
            { id: 'e4', src: 'mem_proc_1', dst: 'dec_new_2', edge_kind: 'shared_evidence' },
          ],
          stats: { total_nodes: 4, total_edges: 4 },
        });
      }
      return ok({ items: [], channels: [], im_sessions: [], doctors: {}, summary: {}, projects: [], clients: [], plugins: [] });
    };
  },
});

(async () => {
  const w = dom.window;
  const doc = w.document;
  const tick = (ms = 60) => new Promise((r) => setTimeout(r, ms));
  const origShowToast = w.showToast;
  w.showToast = (msg) => {
    toasts.push(String(msg));
    if (typeof origShowToast === 'function') origShowToast(msg);
  };
  await tick(200);

  const tab = doc.getElementById('tab-memory');

  // 1. Procedure badge dedupe (常驻原则 without redundant 常驻记忆)
  const utilLeftText = tab.querySelector('.mv2-sheet-util-l')?.textContent || '';
  if (!utilLeftText.includes('常驻原则') || utilLeftText.includes('常驻记忆')) {
    throw new Error('Expected 常驻原则 without duplicate 常驻记忆 pill, got: ' + utilLeftText);
  }

  // 2. Evidence toggle reflects mixed sources + open/closed label + actor humanization + deduped ev.title
  const evToggleCollapsed = tab.querySelector('[data-ma-action="toggle-evidence"]')?.textContent?.trim() || '';
  if (!evToggleCollapsed.includes('查看 1 条来源原话')) {
    throw new Error('Expected 查看 1 条来源原话 for voice evidence, got: ' + evToggleCollapsed);
  }
  tab.querySelector('[data-ma-action="toggle-evidence"]').click();
  await tick(60);
  const evToggleExpanded = tab.querySelector('[data-ma-action="toggle-evidence"]')?.textContent?.trim() || '';
  if (!evToggleExpanded.includes('收起 1 条来源原话')) {
    throw new Error('Expected 收起 1 条来源原话 when expanded, got: ' + evToggleExpanded);
  }
  const evText = tab.querySelector('.mv2-ev-body')?.textContent || '';
  if (evText.includes(' · self') || !evText.includes('语音记录 · 我')) {
    throw new Error('Raw actor self leaked in evidence meta: ' + evText);
  }
  if (tab.querySelector('.ma-ev-title')) {
    throw new Error('Duplicate ev.title matching ep.title should be suppressed');
  }

  // Reverse provenance pill + humanized project display name + deduped parent episode
  tab.querySelector('[data-ma-action="inspect-raw"][data-raw-id="ev_v1"]').click();
  await tick(80);
  const revHtml = tab.querySelector('.ma-detail-col').innerHTML;
  if (!revHtml.includes('原话与关联记忆') || revHtml.includes('原文反查')) {
    throw new Error('Expected 原话与关联记忆 pill in reverse provenance');
  }
  if (!revHtml.includes('Atlas 核心引擎') || revHtml.includes('>atlas-engine<')) {
    throw new Error('Expected humanized project name Atlas 核心引擎 in reverse provenance');
  }
  if (revHtml.includes('所属情景：Voice verification memo')) {
    throw new Error('Duplicate parent episode title should be suppressed in reverse provenance meta');
  }
  tab.querySelector('[data-ma-action="nav-back"]').click();
  await tick(60);

  // 3. Edit mode hides header privacy switch & formats FastAPI 422 array detail without [object Object]
  tab.querySelector('[data-ma-action="toggle-edit"]').click();
  await tick(30);
  if (tab.querySelector('.mv2-priv-toggle')) {
    throw new Error('Header privacy switch must be hidden while editing');
  }
  tab.querySelector('[data-ma-action="save-edit"]').click();
  await tick(80);
  const lastToast = toasts[toasts.length - 1] || '';
  if (lastToast.includes('[object Object]') || !lastToast.includes('kind: Input should be valid kind')) {
    throw new Error('Expected formatted 422 error toast, got: ' + lastToast);
  }
  tab.querySelector('[data-ma-action="cancel-edit"]').click();
  await tick(30);

  // 4. Inline feedback box exposes explicit 保存批注 (verdict="annotated")
  tab.querySelector('[data-ma-action="toggle-more-menu"]').click();
  await tick(20);
  tab.querySelector('[data-ma-action="toggle-feedback-box"]').click();
  await tick(40);
  const fbInput = doc.getElementById('ma_fb_note');
  fbInput.value = 'Remember to also check narrow viewports.';
  const annotateBtn = tab.querySelector('[data-ma-action="feedback-submit"][data-verdict="annotated"]');
  if (!annotateBtn || !annotateBtn.textContent.includes('保存批注')) {
    throw new Error('Missing 保存批注 button in inline feedback box');
  }
  annotateBtn.click();
  await tick(80);
  if (!postCalls.some((c) => c.url === '/api/timeline/memory/feedback' && c.body?.verdict === 'annotated')) {
    throw new Error('Expected POST feedback with verdict="annotated"');
  }

  // 5. Empty search shows search-empty card with 清空搜索; clear-search resets profile selection cleanly
  const searchInp = doc.getElementById('maSearchInput');
  searchInp.value = 'nomatchxyz';
  searchInp.dispatchEvent(new w.Event('input', { bubbles: true }));
  await tick(320);
  const emptyRight = tab.querySelector('.mv2-sheet-empty')?.textContent || '';
  if (!emptyRight.includes('没有找到与「nomatchxyz」匹配的记忆') || emptyRight.includes('点击左侧任意条目')) {
    throw new Error('Expected clean search-empty card without contradictory copy, got: ' + emptyRight);
  }
  tab.querySelector('.mv2-sheet-empty [data-ma-action="clear-search"]').click();
  await tick(120);
  if (w.eval('STATE.maSelectedProfileKey') !== null || w.eval('STATE.memSelectedId') !== 'mem_proc_1') {
    throw new Error('clear-search stranded on profile instead of restoring mem_proc_1');
  }

  // 6. History lens hides topbar #maSearchInput & replaces 恢复 with 查看新版 → on superseded decisions
  tab.querySelector('[data-ma-action="set-lens"][data-value="history"]').click();
  await tick(100);
  if (doc.getElementById('maSearchInput')) {
    throw new Error('Topbar #maSearchInput must be hidden when active lens is 历史');
  }
  const supRow = tab.querySelector('.mv2-history-item[data-history-id="dec_old_1"]');
  if (!supRow || supRow.querySelector('[data-ma-action="wake-item"]')) {
    throw new Error('Superseded decision must NOT render wake-item 恢复 button');
  }
  const jumpNewBtn = supRow.querySelector('[data-ma-action="jump-superseded-by"][data-id="dec_new_2"]');
  if (!jumpNewBtn || !jumpNewBtn.textContent.includes('查看新版 →')) {
    throw new Error('Superseded decision must render 查看新版 → jumping to dec_new_2');
  }
  jumpNewBtn.click();
  await tick(100);
  if (w.eval('STATE.memSelectedId') !== 'dec_new_2' || w.eval('STATE.maLens') !== 'projects') {
    throw new Error('查看新版 → did not jump cleanly to active dec_new_2 in projects lens');
  }

  // 7. Graph view: legend classes + humanized sublabels + SVG DOM preserved across single-click so dblclick works!
  tab.querySelector('[data-ma-action="open-graph-ego"][data-id="dec_new_2"]').click();
  await tick(120);
  tab.querySelector('[data-ma-action="graph-flow"]').click();
  await tick(120);

  const legend = tab.querySelector('.mg-legend');
  if (!legend.querySelector('.mg-leg-line.is-grounded') || !legend.querySelector('.mg-leg-line.is-shared') || !legend.querySelector('.mg-leg-dot.amber')) {
    throw new Error('Expected aligned .mg-legend classes (is-grounded/is-shared/mg-leg-dot.amber)');
  }
  const svgBefore = tab.querySelector('#maGraphCanvas svg.mg-svg');
  if (!svgBefore) throw new Error('Expected mounted SVG in flow mode');
  if (svgBefore.innerHTML.includes('语音记录 · self') || !svgBefore.innerHTML.includes('Atlas 核心引擎')) {
    throw new Error('Expected humanized actor & project names inside graph SVG');
  }
  const nodeBefore = svgBefore.querySelector('.mg-node[data-node-id="mem_proc_1"]');
  nodeBefore.dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
  await tick(80);
  const svgAfter = tab.querySelector('#maGraphCanvas svg.mg-svg');
  if (svgBefore !== svgAfter) {
    throw new Error('Single-click destroyed & replaced svg.mg-svg (breaks native browser dblclick!)');
  }
  nodeBefore.dispatchEvent(new w.MouseEvent('dblclick', { bubbles: true }));
  await tick(120);
  if (w.eval('STATE.maGraphMode') !== 'ego' || w.eval('STATE.maGraphFocusId') !== 'mem_proc_1') {
    throw new Error('Double-click on preserved SVG node did not enter ego mode on mem_proc_1');
  }

  // 8. Narrow compact Ego fit transform (<520px and responsiveCompact <620px) + sticky Flow header offset
  const MG = w.RawMemoryGraph;
  const egoLayout = MG.computeLayout({
    mode: 'ego',
    focus_id: 'mem_proc_1',
    nodes: [
      { id: 'ep_1', node_kind: 'episode', column: 0, label: 'Ep 1' },
      { id: 'ev_1', node_kind: 'raw', column: 1, label: 'Raw 1' },
      { id: 'mem_proc_1', node_kind: 'memory', column: 2, label: 'Focus', is_focus: true },
      { id: 'dec_1', node_kind: 'decision', column: 3, label: 'Sibling' },
    ],
    edges: [
      { id: 'a1', src: 'ev_1', dst: 'ep_1', edge_kind: 'in_episode' },
      { id: 'a2', src: 'mem_proc_1', dst: 'ev_1', edge_kind: 'grounded_by' },
      { id: 'a3', src: 'mem_proc_1', dst: 'dec_1', edge_kind: 'shared_evidence' },
    ],
  });
  const narrowFit = MG.computeFitTransform(egoLayout, 490, 620, { selectedId: 'mem_proc_1', responsiveCompact: true });
  if (narrowFit.k < 0.62 || narrowFit.k > 0.70) {
    throw new Error('Expected narrow 490px compact Ego k in [0.62, 0.70], got ' + narrowFit.k);
  }
  const flowMarkupScrolled = MG.buildSvgMarkup(egoLayout, { selectedId: 'mem_proc_1', transform: { x: 10, y: -180, k: 0.75 } });
  if (flowMarkupScrolled.includes('class="mg-col-layer" transform="translate(0, 0.0)"')) {
    throw new Error('Expected sticky non-zero vertical offset on .mg-col-layer when viewport scrolled down');
  }

  if (w.__errs.length) {
    throw new Error('JSDOM runtime errors: ' + JSON.stringify(w.__errs));
  }
  console.log(JSON.stringify({ ok: true, narrowK: narrowFit.k }));
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""

    env = dict(os.environ)
    env["NODE_PATH"] = str(jsdom_dir)
    proc = subprocess.run(
        [node_bin, "-e", dom_script, str(payload_path)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30.0,
    )
    assert proc.returncode == 0, f"Audit regression JSDOM test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    summary = json.loads(proc.stdout.strip().splitlines()[-1])
    assert summary["ok"] is True


def test_cold_load_navigate_to_memory_item_switches_lens_and_expands_evidence_jsdom(tmp_path: Path) -> None:
    """Cold-load navigateToMemoryItem(id, kind, { expandEvidence: true }) resolves exact lens, project, item, and open provenance once atlas loads."""
    node_bin = shutil.which("node")
    jsdom_dir = _find_jsdom_node_modules()
    assert node_bin, "node binary required for JSDOM UI test"
    assert jsdom_dir is not None, "jsdom package required under extensions/browser/node_modules"

    wb_html = _render_workbench_html()
    payload_path = tmp_path / "cold_nav_payload.json"
    payload_path.write_text(json.dumps({"html": wb_html}), encoding="utf-8")

    dom_script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const data = JSON.parse(fs.readFileSync(process.argv[1], 'utf-8'));

const scrolledIds = [];
const now = Date.now();
const dom = new JSDOM(data.html, {
  url: 'http://127.0.0.1:8765/#today',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.__errs = [];
    win.localStorage.setItem('rawmemory_quickstart_dismissed_v1', '1');
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.navigator.clipboard = { writeText: async () => {} };
    win.HTMLElement.prototype.scrollIntoView = function () {
      const sid = this.getAttribute('data-id') || this.getAttribute('data-history-id') || '';
      if (sid) scrolledIds.push(sid);
    };
    win.fetch = async (url) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/v2/md-memory/index')) return { ok: true, status: 200, json: async () => ({ enabled: false }) };
      if (u.startsWith('/api/memory/atlas')) {
        // Simulate asynchronous network latency on cold start
        await new Promise((r) => setTimeout(r, 40));
        return ok({
          user_profile: { static_traits: ['偏好简洁直接回复'], dynamic_focus: [] },
          project_profiles: {
            'proj-alpha': { display_name: 'Alpha 服务' },
            'proj-beta': { display_name: 'Beta 引擎' },
          },
          memories: [
            {
              id: 'mem_about_1',
              kind: 'preference',
              title: '全局简洁风格',
              body: '所有回复避免客套。',
              project: null,
              scope: 'global',
              privacy_tier: 'shareable',
              evidence_count: 1,
              updated_at: now - 5000,
              evidence_sources: ['ai_chat'],
            },
            {
              id: 'mem_proj_alpha_1',
              kind: 'fact',
              title: 'Alpha 默认端口 9000',
              body: 'Alpha 服务默认监听 9000。',
              project: 'proj-alpha',
              scope: 'project',
              privacy_tier: 'shareable',
              evidence_count: 1,
              updated_at: now - 10000,
              evidence_sources: ['ai_chat'],
            },
            {
              id: 'mem_proj_beta_2',
              kind: 'preference',
              title: 'Beta 引擎必须原地展开溯源',
              body: '冷启动跨页跳转时应精准落到活跃项目 Beta 引擎并自动展开原话。',
              project: 'proj-beta',
              scope: 'project',
              privacy_tier: 'shareable',
              evidence_count: 1,
              updated_at: now - 15000,
              evidence_sources: ['ai_chat'],
            },
            {
              id: 'mem_archived_3',
              kind: 'fact',
              title: '历史归档配置说明',
              body: '旧版配置已归档。',
              project: 'proj-alpha',
              scope: 'project',
              status: 'archived',
              active: false,
              privacy_tier: 'shareable',
              evidence_count: 1,
              updated_at: now - 900000000,
              evidence_sources: ['ai_chat'],
            },
          ],
          decisions: [],
          summary: { active_memories: 3, active_decisions: 0 },
        });
      }
      if (u.startsWith('/api/memory/provenance/mem_proj_beta_2')) {
        return ok({
          target_kind: 'memory',
          target_id: 'mem_proj_beta_2',
          evidence_total: 1,
          evidence_groups: [
            {
              episode_id: 'ep_beta_1',
              title: 'Beta 跳转对齐讨论',
              primary_source: 'ai_chat',
              primary_source_label: 'AI 对话',
              t_start: now - 20000,
              t_end: now - 19000,
              events: [
                {
                  raw_id: 'ev_beta_raw_1',
                  source: 'ai_chat',
                  source_label: 'AI 对话',
                  session_id: 'sess_beta_1',
                  actor: 'self',
                  snippet: '跳转到记忆全景时必须落到 Beta 引擎对应的那条记忆并展开原话。',
                  t_start: now - 20000,
                },
              ],
            },
          ],
          shared_artifacts: [],
        });
      }
      if (u.startsWith('/api/memory/provenance/mem_archived_3')) {
        return ok({
          target_kind: 'memory',
          target_id: 'mem_archived_3',
          evidence_total: 1,
          evidence_groups: [
            {
              episode_id: 'ep_arch_1',
              title: '旧版归档记录',
              primary_source: 'ai_chat',
              events: [{ raw_id: 'ev_arch_1', source: 'ai_chat', actor: 'self', snippet: '旧版已归档。', t_start: now - 900000000 }],
            },
          ],
          shared_artifacts: [],
        });
      }
      return ok({ items: [], summary: {}, projects: [], clients: [], plugins: [], batches: [], runs: [], channels: [] });
    };
  },
});

(async () => {
  const w = dom.window;
  const doc = w.document;
  const tick = (ms = 60) => new Promise((r) => setTimeout(r, ms));
  await tick(120);

  // Simulate genuine cold state: user clicks jump on #today before STATE.memAtlas has loaded!
  w.eval('STATE.memAtlas = null; STATE.memLibrary = null; STATE.maLens = "about"; STATE.maLensExplicit = false; STATE.maActiveProject = ""; STATE.tab = "today";');
  if (w.eval('STATE.tab') !== 'today' || w.eval('STATE.memAtlas') !== null) {
    throw new Error('Expected cold start on #today with STATE.memAtlas === null');
  }

  // Trigger cold-load navigateToMemoryItem to a project memory with expandEvidence: true
  w.navigateToMemoryItem('mem_proj_beta_2', 'memory', { expandEvidence: true });
  const pendingBeforeLoad = w.eval('STATE.maPendingSelectTarget');
  if (!pendingBeforeLoad || pendingBeforeLoad.id !== 'mem_proj_beta_2' || pendingBeforeLoad.expandEvidence !== true) {
    throw new Error('Expected STATE.maPendingSelectTarget to capture cold target before atlas loads');
  }

  await tick(220);

  if (w.eval('STATE.tab') !== 'memory') throw new Error('Expected tab=memory');
  if (w.eval('STATE.maPendingSelectTarget') !== null) throw new Error('Expected maPendingSelectTarget cleared after load');
  if (w.eval('STATE.maLens') !== 'projects') throw new Error('Expected maLens=projects, got ' + w.eval('STATE.maLens'));
  if (w.eval('STATE.maActiveProject') !== 'proj-beta') throw new Error('Expected maActiveProject=proj-beta, got ' + w.eval('STATE.maActiveProject'));
  if (w.eval('STATE.maSelectedKey') !== 'memory:mem_proj_beta_2') throw new Error('Expected maSelectedKey=memory:mem_proj_beta_2, got ' + w.eval('STATE.maSelectedKey'));
  if (w.eval('STATE.maEvidenceOpen["mem_proj_beta_2"]') !== true) throw new Error('Expected evidence open for mem_proj_beta_2');

  const memTab = doc.getElementById('tab-memory');
  const activeRail = memTab.querySelector('.mv2-rail-item.is-selected[data-id="mem_proj_beta_2"]');
  if (!activeRail) throw new Error('Expected .mv2-rail-item.is-selected[data-id="mem_proj_beta_2"]');
  const sheetTitle = memTab.querySelector('.mv2-sheet-title')?.textContent?.trim() || '';
  if (!sheetTitle.includes('Beta 引擎必须原地展开溯源')) {
    throw new Error('Right sheet did not render mem_proj_beta_2, got: ' + sheetTitle);
  }
  const evQuotes = memTab.querySelectorAll('.ma-ev-quote');
  if (evQuotes.length !== 1 || !evQuotes[0].textContent.includes('落到 Beta 引擎对应的那条记忆')) {
    throw new Error('Expected expanded evidence quote on arrival, got count=' + evQuotes.length);
  }
  if (!scrolledIds.includes('mem_proj_beta_2')) {
    throw new Error('Expected scrollIntoView called on mem_proj_beta_2, got: ' + JSON.stringify(scrolledIds));
  }

  // Also test cold-style jump to an archived item -> switches cleanly to history lens & expands row + evidence
  w.eval('STATE.memAtlas = null; STATE.tab = "today";');
  w.navigateToMemoryItem('mem_archived_3', 'memory', { expandEvidence: true });
  await tick(220);
  if (w.eval('STATE.maLens') !== 'history') throw new Error('Expected maLens=history for archived target, got ' + w.eval('STATE.maLens'));
  if (w.eval('STATE.maHistoryExpandedKey') !== 'memory:mem_archived_3') throw new Error('Expected maHistoryExpandedKey=memory:mem_archived_3');
  if (!memTab.querySelector('.mv2-history-item.is-open[data-history-id="mem_archived_3"] .ma-ev-quote')) {
    throw new Error('Expected archived history item expanded with provenance quote');
  }
  if (w.__errs.length) {
    throw new Error('JSDOM runtime errors: ' + JSON.stringify(w.__errs));
  }
  console.log(JSON.stringify({ ok: true, scrolledIds }));
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""

    env = dict(os.environ)
    env["NODE_PATH"] = str(jsdom_dir)
    proc = subprocess.run(
        [node_bin, "-e", dom_script, str(payload_path)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30.0,
    )
    assert proc.returncode == 0, f"Cold-load navigation JSDOM test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    summary = json.loads(proc.stdout.strip().splitlines()[-1])
    assert summary["ok"] is True


