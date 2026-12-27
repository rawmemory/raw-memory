"""UI smoke & layout tests for REC-151 Cross-Channel Reverse Provenance, Scale Windowing & Ego Zoom."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from context_eval.workbench import _render_workbench_html

_ASSETS_DIR = Path(__file__).resolve().parents[1] / "packages" / "eval" / "src" / "context_eval" / "workbench_assets"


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
            main_root = common_git.parent
            cand = main_root / "extensions" / "browser" / "node_modules"
            if (cand / "jsdom").exists():
                return cand
    except Exception:
        pass
    return None


def test_reverse_provenance_syntax_and_no_inline_handlers() -> None:
    node_bin = shutil.which("node")
    assert node_bin, "node binary required for JS syntax verification"

    for name in ("channels.js", "memory_atlas.js", "memory_graph.js", "core.js"):
        res = subprocess.run(
            [node_bin, "--check", str(_ASSETS_DIR / name)],
            capture_output=True,
            text=True,
            timeout=10.0,
        )
        assert res.returncode == 0, f"JS syntax error in {name}: {res.stderr}"

    channels_src = (_ASSETS_DIR / "channels.js").read_text(encoding="utf-8")
    m = re.search(r"function _renderDerivedMemoryBadge\([\s\S]*?\n\}", channels_src)
    assert m is not None, "_renderDerivedMemoryBadge helper missing in channels.js"
    assert not re.search(r"\bon(?:click|change|input)\s*=", m.group(0), flags=re.IGNORECASE), (
        "Inline event handler forbidden inside _renderDerivedMemoryBadge"
    )

    for name in ("memory_atlas.js", "memory_graph.js"):
        src = (_ASSETS_DIR / name).read_text(encoding="utf-8")
        bad = re.search(r"\bon(?:click|change|input|keydown|mouseover|mouseout|dblclick)\s*=", src, flags=re.IGNORECASE)
        assert bad is None, f"Unexpected inline event handler in {name}: {bad.group(0)!r}"

    css_src = (_ASSETS_DIR / "workbench.css").read_text(encoding="utf-8")
    assert ".hidden { display: none !important; }" in css_src
    for token in (".ch-derived-pill", ".ma-show-more-btn", ".ma-load-more-bar"):
        assert token in css_src, f"Missing CSS selector {token} in workbench.css"


def test_ego_graph_compact_zoom_and_flow_fit() -> None:
    node_bin = shutil.which("node")
    assert node_bin, "node binary required for Ego-Graph zoom unit test"
    graph_js_path = str(_ASSETS_DIR / "memory_graph.js")

    script = r"""
const MG = require(process.argv[1]);

// 1. 11-node 4-column Ego-Graph (1 episode, 4 raws, 1 focus memory, 5 siblings + right arc)
const ego11 = {
  mode: 'ego',
  focus_id: 'mem_focus',
  truncated: false,
  nodes: [
    { id: 'ep_1', node_kind: 'episode', column: 0, label: '架构设计与评审情景', degree: 4 },
    { id: 'ev_1', node_kind: 'raw', column: 1, label: '核心需求讨论原文第一条', degree: 3, meta: { derived_count: 2, source_label: 'AI 对话' } },
    { id: 'ev_2', node_kind: 'raw', column: 1, label: '性能基线压测原文', degree: 2, meta: { source_label: '笔记' } },
    { id: 'ev_3', node_kind: 'raw', column: 1, label: '隐私边界校验记录', degree: 2, meta: { source_label: '剪贴板' } },
    { id: 'ev_4', node_kind: 'raw', column: 1, label: '组件交互细节讨论', degree: 2, meta: { source_label: 'AI 对话' } },
    { id: 'mem_focus', node_kind: 'memory', column: 2, label: '聚焦核心记忆：保持纯 SVG 确定性布局', is_focus: true, kind: 'preference', degree: 6 },
    { id: 'mem_s1', node_kind: 'memory', column: 3, label: '关联记忆一', kind: 'fact', degree: 2 },
    { id: 'mem_s2', node_kind: 'memory', column: 3, label: '关联记忆二', kind: 'workflow', degree: 2 },
    { id: 'dec_s3', node_kind: 'decision', column: 3, label: '旧版布局决策', kind: 'decision', status: 'superseded', degree: 2 },
    { id: 'dec_s4', node_kind: 'decision', column: 3, label: '新版布局决策', kind: 'decision', status: 'active', degree: 2 },
    { id: 'mem_s5', node_kind: 'memory', column: 3, label: '关联记忆五', kind: 'procedure', degree: 1 },
  ],
  edges: [
    { id: 'e1', src: 'ev_1', dst: 'ep_1', edge_kind: 'in_episode' },
    { id: 'e2', src: 'ev_2', dst: 'ep_1', edge_kind: 'in_episode' },
    { id: 'e3', src: 'ev_3', dst: 'ep_1', edge_kind: 'in_episode' },
    { id: 'e4', src: 'ev_4', dst: 'ep_1', edge_kind: 'in_episode' },
    { id: 'e5', src: 'mem_focus', dst: 'ev_1', edge_kind: 'grounded_by' },
    { id: 'e6', src: 'mem_focus', dst: 'ev_2', edge_kind: 'grounded_by' },
    { id: 'e7', src: 'mem_focus', dst: 'ev_3', edge_kind: 'grounded_by' },
    { id: 'e8', src: 'mem_focus', dst: 'ev_4', edge_kind: 'grounded_by' },
    { id: 'e9', src: 'mem_focus', dst: 'mem_s1', edge_kind: 'shared_evidence' },
    { id: 'e10', src: 'mem_focus', dst: 'mem_s2', edge_kind: 'shared_evidence' },
    { id: 'e11', src: 'mem_focus', dst: 'dec_s4', edge_kind: 'shared_evidence' },
    { id: 'e12', src: 'dec_s3', dst: 'dec_s4', edge_kind: 'supersedes' },
    { id: 'e13', src: 'mem_focus', dst: 'mem_s5', edge_kind: 'shared_evidence' },
  ],
};

const layout11 = MG.computeLayout(ego11);
if (!layout11.isCompactEgo) throw new Error('Expected 11-node Ego graph to activate compact Ego mode');

// Check zoom at typical 1440x900 desktop graph pane (740x700) and JSDOM default (820x520)
const fitDesktop = MG.computeFitTransform(layout11, 740, 700);
if (fitDesktop.k < 0.84 || fitDesktop.k > 1.05) {
  throw new Error('Expected compact 11-node Ego zoom in [0.84, 1.05] at 740x700, got ' + fitDesktop.k + ' (layout ' + layout11.width + 'x' + layout11.height + ')');
}
const fitWide = MG.computeFitTransform(layout11, 820, 520);
if (fitWide.k < 0.85 || fitWide.k > 1.05) {
  throw new Error('Expected compact 11-node Ego zoom in [0.85, 1.05] at 820x520, got ' + fitWide.k);
}

// Verify SVG builds cleanly with proportional truncation (ellipsis for long CJK labels, no overflow)
const svg11 = MG.buildSvgMarkup(layout11, { selectedId: 'mem_focus', transform: fitDesktop });
if (!svg11.includes('…')) throw new Error('Expected CJK truncation ellipsis in compact Ego SVG');
if (!svg11.includes('共享×2')) throw new Error('Expected shared hub pill in compact Ego SVG');

// 2. 3-column Episode Ego-Graph fits crisply near 1.0x
const epEgo = {
  mode: 'ego',
  focus_id: 'ep_1',
  nodes: [
    { id: 'ep_1', node_kind: 'episode', column: 0, label: 'Focused Episode', is_focus: true },
    { id: 'ev_1', node_kind: 'raw', column: 1, label: 'Raw Turn 1' },
    { id: 'ev_2', node_kind: 'raw', column: 1, label: 'Raw Turn 2' },
    { id: 'mem_1', node_kind: 'memory', column: 2, label: 'Derived Memory 1' },
    { id: 'dec_1', node_kind: 'decision', column: 2, label: 'Derived Decision 1' },
  ],
  edges: [
    { id: 'a1', src: 'ev_1', dst: 'ep_1', edge_kind: 'in_episode' },
    { id: 'a2', src: 'ev_2', dst: 'ep_1', edge_kind: 'in_episode' },
    { id: 'a3', src: 'mem_1', dst: 'ev_1', edge_kind: 'grounded_by' },
    { id: 'a4', src: 'dec_1', dst: 'ev_2', edge_kind: 'grounded_by' },
  ],
};
const lEp = MG.computeLayout(epEgo);
const fitEp = MG.computeFitTransform(lEp, 740, 700);
if (fitEp.k < 0.85 || fitEp.k > 1.05) {
  throw new Error('Expected 3-col Episode Ego zoom in [0.85, 1.05], got ' + fitEp.k);
}

// 3. Large 80-node Flow DAG stays in normal Flow sizing and fits within bounds
const flowNodes = [];
const flowEdges = [];
for (let i = 0; i < 18; i++) flowNodes.push({ id: `ep_${i}`, node_kind: 'episode', column: 0, label: `Episode ${i}` });
for (let i = 0; i < 34; i++) {
  flowNodes.push({ id: `ev_${i}`, node_kind: 'raw', column: 1, label: `Raw ${i}` });
  flowEdges.push({ id: `ie_${i}`, src: `ev_${i}`, dst: `ep_${i % 18}`, edge_kind: 'in_episode' });
}
for (let i = 0; i < 28; i++) {
  flowNodes.push({ id: `mem_${i}`, node_kind: 'memory', column: 2, label: `Memory ${i}` });
  flowEdges.push({ id: `gb_${i}`, src: `mem_${i}`, dst: `ev_${i}`, edge_kind: 'grounded_by' });
}
const lFlow = MG.computeLayout({ mode: 'flow', nodes: flowNodes, edges: flowEdges });
if (lFlow.isCompactEgo) throw new Error('Flow DAG must not use compact Ego mode');
const fitFlow = MG.computeFitTransform(lFlow, 740, 700);
if (fitFlow.k < 0.42 || fitFlow.k > 1.05) {
  throw new Error('Expected 80-node Flow zoom clamped cleanly in [0.42, 1.05], got ' + fitFlow.k);
}
"""

    res = subprocess.run([node_bin, "-e", script, graph_js_path], capture_output=True, text=True, timeout=15.0)
    assert res.returncode == 0, f"Ego zoom layout test failed:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}"


def test_reverse_provenance_badges_cold_tab_navigation_and_scale_windowing(tmp_path: Path) -> None:
    node_bin = shutil.which("node")
    jsdom_dir = _find_jsdom_node_modules()
    assert node_bin, "node binary required for Reverse Provenance JSDOM test"
    assert jsdom_dir is not None, "jsdom package required under extensions/browser/node_modules"

    wb_html = _render_workbench_html()
    now_ms = 1_765_000_000_000
    xss_payload = '<img src=x onerror="window.__revXss=1">'

    channels_status = {
        "channels": [
            {
                "source": "notes.obsidian",
                "product_name": "Obsidian 笔记",
                "is_plugin": False,
                "category": "first_party",
                "default_privacy": "shareable",
                "counts": {"total": 2, "shareable": 2, "local_only": 0},
            },
            {
                "source": "ai_chat",
                "product_name": "AI 对话",
                "is_plugin": False,
                "category": "first_party",
                "default_privacy": "shareable",
                "counts": {"total": 2, "shareable": 2, "local_only": 0},
            },
        ],
        "im_sessions": [],
        "doctors": {},
    }

    obsidian_events = {
        "total": 2,
        "shareable": 2,
        "local_only": 0,
        "by_kind": {"note": 2},
        "by_sub": {},
        "stats": {},
        "items": [
            {
                "id": "ev_raw_derived",
                "source": "notes.obsidian",
                "kind": "note",
                "title": f"Architecture RFC {xss_payload}",
                "body_text": "Local-first architecture note that produced durable memories.",
                "privacy_tier": "shareable",
                "t_start": now_ms - 10_000,
                "derived_count": 3,
                "derived_memory_count": 2,
                "derived_decision_count": 1,
                "context": {"vault": "workspace"},
            },
            {
                "id": "ev_raw_none",
                "source": "notes.obsidian",
                "kind": "note",
                "title": "Scratchpad without memories",
                "body_text": "Ordinary un-distilled note.",
                "privacy_tier": "shareable",
                "t_start": now_ms - 20_000,
                "derived_count": 0,
                "derived_memory_count": 0,
                "derived_decision_count": 0,
                "context": {"vault": "workspace"},
            },
        ],
    }

    ai_sessions = {
        "total_sessions": 1,
        "total_turns": 2,
        "by_provider": {"codex": 1},
        "sessions": [
            {
                "session_id": "sess_alpha",
                "title": "Scale Architecture Session",
                "provider": "codex",
                "project": "alpha-core",
                "turn_count": 2,
                "user_turns": 1,
                "last_t_start": now_ms - 5_000,
                "privacy_tier": "shareable",
                "preview": "Let us design reverse provenance badges.",
            }
        ],
    }

    ai_turns = {
        "total_turns": 2,
        "turns": [
            {
                "id": "ev_turn_derived",
                "role": "user",
                "provider": "codex",
                "turn_index": 0,
                "t_start": now_ms - 8_000,
                "privacy_tier": "shareable",
                "body_text": "Always keep graph layout deterministic with zero external CDN.",
                "derived_count": 2,
                "derived_memory_count": 1,
                "derived_decision_count": 1,
            },
            {
                "id": "ev_turn_plain",
                "role": "assistant",
                "provider": "codex",
                "turn_index": 1,
                "t_start": now_ms - 6_000,
                "privacy_tier": "shareable",
                "body_text": "Acknowledged, implementing pure SVG layout.",
                "derived_count": 0,
                "derived_memory_count": 0,
                "derived_decision_count": 0,
            },
        ],
    }

    # Build 260 synthetic memories for Page 1 (120 in alpha-core/fact + 140 in beta-core/preference)
    # and 60 synthetic memories for Page 2 (offset=260, has_more=False)
    page1_memories = []
    for i in range(120):
        page1_memories.append(
            {
                "id": f"mem_a_{i:03d}",
                "artifact_type": "memory",
                "kind": "fact",
                "kind_label": "事实",
                "title": f"Alpha Fact #{i}",
                "body": f"Durable fact number {i} for scale windowing.",
                "project": "alpha-core",
                "scope": "project",
                "privacy_tier": "shareable",
                "trust_level": "user_direct",
                "status": "active",
                "active": True,
                "evidence_count": 1,
                "evidence_sources": ["notes.obsidian"],
                "shared_evidence_count": 0,
                "updated_at": now_ms - i * 1000,
            }
        )
    for i in range(140):
        page1_memories.append(
            {
                "id": f"mem_b_{i:03d}",
                "artifact_type": "memory",
                "kind": "preference",
                "kind_label": "偏好",
                "title": f"Beta Pref #{i}",
                "body": f"Preference number {i}.",
                "project": "beta-core",
                "scope": "project",
                "privacy_tier": "shareable",
                "trust_level": "user_direct",
                "status": "active",
                "active": True,
                "evidence_count": 1,
                "evidence_sources": ["ai_chat"],
                "shared_evidence_count": 0,
                "updated_at": now_ms - (200 + i) * 1000,
            }
        )

    page2_memories = [
        {
            "id": f"mem_c_{i:03d}",
            "artifact_type": "memory",
            "kind": "workflow",
            "kind_label": "工作流",
            "title": f"Gamma Workflow #{i}",
            "body": f"Paginated workflow {i}.",
            "project": "gamma-core",
            "scope": "project",
            "privacy_tier": "shareable",
            "trust_level": "user_direct",
            "status": "active",
            "active": True,
            "evidence_count": 1,
            "evidence_sources": ["ai_chat"],
            "shared_evidence_count": 0,
            "updated_at": now_ms - (500 + i) * 1000,
        }
        for i in range(60)
    ]

    atlas_page_1 = {
        "user_profile": {"profile_key": "self", "static_traits": ["Local-first"], "dynamic_focus": []},
        "project_profiles": {
            "alpha-core": {"project": "alpha-core", "display_name": "Alpha Core", "summary": "Core"},
            "beta-core": {"project": "beta-core", "display_name": "Beta Core", "summary": "Beta"},
        },
        "memories": page1_memories,
        "decisions": [],
        "summary": {"active_memories": 320, "active_decisions": 0, "total_matched": 320, "truncated": True},
        "pagination": {"total": 320, "limit": 260, "offset": 0, "has_more": True},
    }
    atlas_page_2 = {
        "user_profile": atlas_page_1["user_profile"],
        "project_profiles": {
            "gamma-core": {"project": "gamma-core", "display_name": "Gamma Core", "summary": "Gamma"},
        },
        "memories": page2_memories,
        "decisions": [],
        "summary": {"active_memories": 320, "active_decisions": 0, "total_matched": 320, "truncated": False},
        "pagination": {"total": 320, "limit": 260, "offset": 260, "has_more": False},
    }

    def _ego_raw_graph(ev_id: str, label: str) -> dict:
        return {
            "mode": "ego",
            "focus_id": ev_id,
            "truncated": False,
            "nodes": [
                {"id": "ep_1", "node_kind": "episode", "column": 0, "label": "Source Episode", "privacy_tier": "shareable", "degree": 1},
                {"id": ev_id, "node_kind": "raw", "column": 2, "label": label, "is_focus": True, "privacy_tier": "shareable", "degree": 3, "meta": {"derived_count": 2, "source_label": "Obsidian 笔记"}},
                {"id": "mem_a_000", "node_kind": "memory", "column": 3, "label": "Derived Memory Alpha", "kind": "fact", "privacy_tier": "shareable", "degree": 1},
                {"id": "dec_1", "node_kind": "decision", "column": 3, "label": "Derived Decision Alpha", "kind": "decision", "privacy_tier": "shareable", "degree": 1},
            ],
            "edges": [
                {"id": "e1", "src": ev_id, "dst": "ep_1", "edge_kind": "in_episode"},
                {"id": "e2", "src": "mem_a_000", "dst": ev_id, "edge_kind": "grounded_by"},
                {"id": "e3", "src": "dec_1", "dst": ev_id, "edge_kind": "grounded_by"},
            ],
            "stats": {"total_nodes": 4, "total_edges": 3, "artifacts": 2, "raw_events": 1, "episodes": 1, "shared_raw_hubs": 1, "query_ms": 1.1},
        }

    def _prov_raw(ev_id: str, title: str) -> dict:
        return {
            "target_kind": "raw",
            "target": {
                "id": ev_id,
                "source": "notes.obsidian",
                "source_label": "Obsidian 笔记",
                "title": title,
                "body_preview": "Verbatim source body.",
                "privacy_tier": "shareable",
                "t_start": now_ms - 10_000,
            },
            "derived_memories": [
                {"id": "mem_a_000", "artifact_type": "memory", "kind": "fact", "kind_label": "事实", "title": "Derived Memory Alpha", "project": "alpha-core"}
            ],
            "derived_decisions": [
                {"id": "dec_1", "artifact_type": "decision", "kind": "decision", "kind_label": "决策", "title": "Derived Decision Alpha", "project": "alpha-core"}
            ],
            "exchange_window": [],
            "l1_links": [],
        }

    payload_path = tmp_path / "rec151_payload.json"
    payload_path.write_text(
        json.dumps(
            {
                "wbHtml": wb_html,
                "channelsStatus": channels_status,
                "obsidianEvents": obsidian_events,
                "aiSessions": ai_sessions,
                "aiTurns": ai_turns,
                "atlasPage1": atlas_page_1,
                "atlasPage2": atlas_page_2,
                "egoByEv": {
                    "ev_raw_derived": _ego_raw_graph("ev_raw_derived", "Architecture RFC"),
                    "ev_turn_derived": _ego_raw_graph("ev_turn_derived", "Always keep graph deterministic"),
                },
                "provByEv": {
                    "ev_raw_derived": _prov_raw("ev_raw_derived", "Architecture RFC"),
                    "ev_turn_derived": _prov_raw("ev_turn_derived", "Always keep graph deterministic"),
                },
            }
        ),
        encoding="utf-8",
    )

    dom_script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');

const data = JSON.parse(fs.readFileSync(process.argv[1], 'utf-8'));
const html = data.wbHtml.replace(/<script>[\s\S]*?<\/script>/i, (m) => m);

const dom = new JSDOM(html, {
  url: 'http://127.0.0.1:8765/#channels/notes.obsidian',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.__revXss = 0;
    win.__errs = [];
    win.__fetches = [];
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.navigator.clipboard = { writeText: async () => {} };
    win.fetch = async (url) => {
      const u = String(url);
      win.__fetches.push(u);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/channels/status')) return ok(data.channelsStatus);
      if (u.startsWith('/api/channels/source/notes.obsidian/events')) return ok(data.obsidianEvents);
      if (u.startsWith('/api/channels/ai_chat/sessions')) return ok(data.aiSessions);
      if (u.startsWith('/api/channels/ai_chat/session/sess_alpha/turns')) return ok(data.aiTurns);
      if (u.startsWith('/api/v2/md-memory/index')) return { ok: true, status: 200, json: async () => ({ enabled: false }) };
      if (u.startsWith('/api/memory/atlas')) {
        if (u.includes('offset=260')) return ok(data.atlasPage2);
        return ok(data.atlasPage1);
      }
      if (u.startsWith('/api/memory/graph')) {
        if (u.includes('focus_id=ev_turn_derived')) return ok(data.egoByEv.ev_turn_derived);
        return ok(data.egoByEv.ev_raw_derived);
      }
      if (u.startsWith('/api/memory/provenance/ev_turn_derived')) return ok(data.provByEv.ev_turn_derived);
      if (u.startsWith('/api/memory/provenance/ev_raw_derived')) return ok(data.provByEv.ev_raw_derived);
      if (u.startsWith('/api/memory/provenance/')) {
        return ok({ target_kind: 'memory', target: data.atlasPage1.memories[0], episodes: [], shared_artifacts: [], supersession_chain: [] });
      }
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: {} });
      return ok({});
    };
  },
});

const tick = (ms = 60) => new Promise((r) => setTimeout(r, ms));

(async () => {
  await tick(100);

  // Force cold-tab precondition: user is on #channels/notes.obsidian and memAtlas has NEVER been loaded yet
  dom.window.eval('STATE.memAtlas = null; STATE.memLibrary = null; STATE.maGraphData = null;');
  dom.window.eval('switchTab("channels", "notes.obsidian");');
  await tick(120);

  const chEl = dom.window.document.getElementById('tab-channels');
  const badges = Array.from(chEl.querySelectorAll('.ch-derived-pill'));
  if (!badges.length) throw new Error('Expected reverse provenance badge on notes.obsidian event with derived_count > 0');
  if (badges.some((b) => b.getAttribute('data-event-id') === 'ev_raw_none')) {
    throw new Error('Must NOT render derived badge when derived_count === 0');
  }
  if (badges.some((b) => b.hasAttribute('onclick'))) {
    throw new Error('Forbidden inline onclick attribute on .ch-derived-pill');
  }
  const derivedBadge = badges.find((b) => b.getAttribute('data-event-id') === 'ev_raw_derived');
  if (!derivedBadge || !derivedBadge.textContent.includes('已沉淀 3 条记忆')) {
    throw new Error('Unexpected badge text: ' + (derivedBadge && derivedBadge.textContent));
  }
  const tip = derivedBadge.getAttribute('title') || '';
  if (!tip.includes('2 条记忆') || !tip.includes('1 条决策')) {
    throw new Error('Expected memory/decision breakdown in badge tooltip, got: ' + tip);
  }
  if (dom.window.__revXss !== 0) throw new Error('XSS executed on raw stream badge');

  // Click badge from COLD tab-channels -> must switch to tab-memory, focus ev_raw_derived in Ego-Graph + Reverse Provenance Drawer
  const fetchesBefore = dom.window.__fetches.length;
  derivedBadge.click();
  await tick(160);

  if (dom.window.eval('STATE.tab') !== 'memory') {
    throw new Error('Clicking derived badge did not switch to tab-memory');
  }
  if (dom.window.location.hash !== '#memory/focus/ev_raw_derived') {
    throw new Error('Expected hash #memory/focus/ev_raw_derived, got ' + dom.window.location.hash);
  }
  const newFetches = dom.window.__fetches.slice(fetchesBefore);
  const egoCalls = newFetches.filter((u) => u.startsWith('/api/memory/graph') && u.includes('mode=ego') && u.includes('focus_id=ev_raw_derived'));
  if (egoCalls.length !== 1) {
    throw new Error('Expected exactly 1 Ego-Graph fetch for ev_raw_derived (no duplicate refetch), got ' + egoCalls.length + ': ' + JSON.stringify(egoCalls));
  }
  if (!newFetches.some((u) => u.startsWith('/api/memory/provenance/ev_raw_derived') && u.includes('target_kind=raw'))) {
    throw new Error('Expected reverse provenance fetch for ev_raw_derived');
  }
  const memEl = dom.window.document.getElementById('tab-memory');
  if (!memEl.querySelector('svg.mg-svg .mg-node[data-node-id="ev_raw_derived"]')) {
    throw new Error('Expected focused raw node ev_raw_derived mounted in SVG Ego-Graph');
  }
  const drawerText = memEl.querySelector('.ma-detail-col').textContent || '';
  if (!drawerText.includes('由此原文衍生出的记忆与决策') || !drawerText.includes('Derived Memory Alpha') || !drawerText.includes('Derived Decision Alpha')) {
    throw new Error('Reverse provenance drawer missing derived memories/decisions');
  }

  // Test AI Chat turn reverse provenance badge + click navigation
  dom.window.eval('switchTab("channels", "ai_chat");');
  await tick(150);
  const aiBadges = Array.from(chEl.querySelectorAll('.ai-turn .ch-derived-pill'));
  if (aiBadges.length !== 1) {
    throw new Error('Expected exactly 1 derived badge across 2 AI chat turns, got ' + aiBadges.length);
  }
  if (aiBadges[0].getAttribute('data-event-id') !== 'ev_turn_derived' || !aiBadges[0].textContent.includes('已沉淀 2 条记忆')) {
    throw new Error('Unexpected AI turn badge: ' + aiBadges[0].textContent);
  }
  aiBadges[0].click();
  await tick(160);
  if (dom.window.eval('STATE.tab') !== 'memory' || dom.window.location.hash !== '#memory/focus/ev_turn_derived') {
    throw new Error('AI chat turn badge did not navigate to #memory/focus/ev_turn_derived');
  }
  if (!memEl.querySelector('svg.mg-svg .mg-node[data-node-id="ev_turn_derived"]')) {
    throw new Error('Expected focused AI turn node ev_turn_derived in Ego-Graph');
  }

  // Test Scale Windowing on 260 synthetic memories (活跃项目 -> alpha-core rail) + server pagination.has_more
  memEl.querySelector('[data-ma-action="set-view-mode"][data-value="tree"]').click();
  await tick(60);
  memEl.querySelector('[data-ma-action="set-lens"][data-value="projects"]')?.click();
  await tick(40);
  memEl.querySelector('[data-ma-action="select-project"][data-project="alpha-core"]')?.click();
  await tick(60);

  const showMoreBtns = Array.from(memEl.querySelectorAll('[data-ma-action="show-more-group"]'));
  if (!showMoreBtns.length) {
    throw new Error('Expected 显示更多 incremental batch button on large memory groups');
  }
  const alphaBtn = showMoreBtns.find((b) => (b.getAttribute('data-bucket-id') || '').includes('alpha-core'));
  if (!alphaBtn || !alphaBtn.textContent.includes('显示更多 (剩余 70 条)')) {
    throw new Error('Expected 显示更多 (剩余 70 条) for 120-item alpha-core group, got: ' + (alphaBtn && alphaBtn.textContent));
  }
  const alphaList = alphaBtn.closest('.ma-leaf-list');
  if (alphaList.querySelectorAll('.ma-leaf').length !== 50) {
    throw new Error('Expected initial batch of 50 leaves in alpha-core group, got ' + alphaList.querySelectorAll('.ma-leaf').length);
  }

  // Click 显示更多 once -> 100 leaves, 剩余 20 条
  alphaBtn.click();
  await tick(40);
  const alphaBtn2 = Array.from(memEl.querySelectorAll('[data-ma-action="show-more-group"]')).find((b) => (b.getAttribute('data-bucket-id') || '').includes('alpha-core'));
  if (!alphaBtn2 || !alphaBtn2.textContent.includes('显示更多 (剩余 20 条)')) {
    throw new Error('Expected 显示更多 (剩余 20 条) after first batch click, got: ' + (alphaBtn2 && alphaBtn2.textContent));
  }
  if (alphaBtn2.closest('.ma-leaf-list').querySelectorAll('.ma-leaf').length !== 100) {
    throw new Error('Expected 100 rendered leaves after first batch click');
  }

  // Click 显示更多 again -> all 120 rendered, button removed
  alphaBtn2.click();
  await tick(40);
  const alphaBtn3 = Array.from(memEl.querySelectorAll('[data-ma-action="show-more-group"]')).find((b) => (b.getAttribute('data-bucket-id') || '').includes('alpha-core'));
  if (alphaBtn3) throw new Error('Expected 显示更多 button to disappear once all 120 items are visible');

  // Server pagination: 加载更多记忆 when atlas.pagination.has_more === true
  const loadMoreBtn = memEl.querySelector('[data-ma-action="load-more-atlas"]');
  if (!loadMoreBtn || !loadMoreBtn.textContent.includes('加载更多记忆')) {
    throw new Error('Expected 加载更多记忆 pagination button when has_more=true');
  }
  loadMoreBtn.click();
  await tick(120);
  if (!dom.window.__fetches.some((u) => u.startsWith('/api/memory/atlas') && u.includes('offset=260'))) {
    throw new Error('Expected /api/memory/atlas?offset=260 request on load-more click');
  }
  if (dom.window.eval('STATE.memAtlas.memories.length') !== 320) {
    throw new Error('Expected merged 320 memories after page 2 load, got ' + dom.window.eval('STATE.memAtlas.memories.length'));
  }
  if (memEl.querySelector('[data-ma-action="load-more-atlas"]')) {
    throw new Error('Expected 加载更多记忆 button to disappear once has_more=false');
  }

  if (dom.window.__errs.length) {
    console.error('JSDOM runtime errors:', dom.window.__errs);
    process.exit(1);
  }
})();
"""

    env = os.environ.copy()
    existing_np = env.get("NODE_PATH", "")
    env["NODE_PATH"] = f"{jsdom_dir}{os.pathsep}{existing_np}" if existing_np else str(jsdom_dir)
    res = subprocess.run(
        [node_bin, "-e", dom_script, str(payload_path)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30.0,
    )
    assert res.returncode == 0, f"Reverse Provenance JSDOM test failed:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}"
