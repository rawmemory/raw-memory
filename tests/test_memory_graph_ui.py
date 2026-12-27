"""Pure-SVG layout unit tests and JSDOM interactive smoke tests for Memory Graph UI (REC-150)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from context_eval.workbench import (
    _ASSETS_DIR,
    _WORKBENCH_JS_MODULES,
    _render_workbench_html,
    create_workbench_app,
)
from context_hub.store import HubStore

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _find_jsdom_node_modules() -> Path | None:
    """Locate `extensions/browser/node_modules` in repo root or linked git worktree common parent."""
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


def test_memory_graph_module_registered_syntax_and_hygiene(tmp_path: Path) -> None:
    assert "memory_graph.js" in _WORKBENCH_JS_MODULES
    assert "memory_atlas.js" in _WORKBENCH_JS_MODULES
    assert _WORKBENCH_JS_MODULES.index("memory_graph.js") < _WORKBENCH_JS_MODULES.index("memory_atlas.js")

    graph_js = _ASSETS_DIR / "memory_graph.js"
    atlas_js = _ASSETS_DIR / "memory_atlas.js"
    wb_css = _ASSETS_DIR / "workbench.css"

    assert graph_js.is_file()
    graph_src = graph_js.read_text(encoding="utf-8")
    atlas_src = atlas_js.read_text(encoding="utf-8")
    css_src = wb_css.read_text(encoding="utf-8")

    # REC-103: zero inline DOM/SVG event handlers
    for name, src in (("memory_graph.js", graph_src), ("memory_atlas.js", atlas_src)):
        inline_ev = re.search(
            r"\bon(?:click|dblclick|mouseover|mouseout|input|change|submit|keydown|keyup)\s*=",
            src,
            re.IGNORECASE,
        )
        assert inline_ev is None, f"Unexpected inline event handler in {name}: {inline_ev.group(0)!r}"

    # Phase 2 enabled: no disabled "即将上线" stub remaining on Graph switch
    assert "mode-graph-soon" not in atlas_src
    assert "即将上线" not in atlas_src

    # Preserve engineering guard CSS rule and scoped graph styles
    assert ".hidden { display: none !important; }" in css_src
    assert ".mg-svg {" in css_src
    assert ".mg-node.is-dimmed {" in css_src
    assert "opacity: 0.14;" in css_src

    # Syntax check across all modular workbench JS assets
    if shutil.which("node"):
        for mod in _WORKBENCH_JS_MODULES:
            subprocess.run(["node", "--check", str(_ASSETS_DIR / mod)], check=True, timeout=10.0)

    # Modular asset serving check
    hub_dir = tmp_path / "hub_mg_ui"
    HubStore(hub_dir)
    client = TestClient(create_workbench_app(hub_dir))
    r_asset = client.get("/assets/memory_graph.js")
    assert r_asset.status_code == 200
    assert "javascript" in r_asset.headers["content-type"]
    assert "RawMemoryGraph" in r_asset.text


def test_memory_graph_pure_layout_barycenter_arcs_and_highlight() -> None:
    node_bin = shutil.which("node")
    assert node_bin, "node binary required for pure layout unit test"
    graph_js_path = str(_ASSETS_DIR / "memory_graph.js")

    script = r"""
const MG = require(process.argv[1]);

// 1. Barycenter crossing minimization test: crossed edges should untangle to 0 crossings
const crossedGraph = {
  mode: 'flow',
  focus_id: null,
  truncated: false,
  nodes: [
    { id: 'ep_a', node_kind: 'episode', column: 0, label: 'Episode A', degree: 1 },
    { id: 'ep_b', node_kind: 'episode', column: 0, label: 'Episode B', degree: 1 },
    { id: 'ev_1', node_kind: 'raw', column: 1, label: 'Raw 1', degree: 1 },
    { id: 'ev_2', node_kind: 'raw', column: 1, label: 'Raw 2', degree: 1 },
  ],
  edges: [
    { id: 'e1', src: 'ev_2', dst: 'ep_a', edge_kind: 'in_episode' },
    { id: 'e2', src: 'ev_1', dst: 'ep_b', edge_kind: 'in_episode' },
  ],
};
const lCross = MG.computeLayout(crossedGraph);
if (lCross.crossings !== 0) {
  throw new Error('Expected barycenter sweep to eliminate crossings, got ' + lCross.crossings);
}

// 2. Determinism + 3-column Flow layout + Shared Hub + right-margin Supersedes arc
const flowGraph = {
  mode: 'flow',
  focus_id: null,
  truncated: false,
  nodes: [
    { id: 'ep_1', node_kind: 'episode', column: 0, label: '设计评审情景', privacy_tier: 'shareable', degree: 1 },
    { id: 'ep_2', node_kind: 'episode', column: 0, label: '独立情景', privacy_tier: 'shareable', degree: 1 },
    { id: 'ev_hub', node_kind: 'raw', column: 1, label: '共享核心原文<img src=x onerror=alert(1)>', privacy_tier: 'shareable', degree: 3, meta: { owner_count: 2, source_label: 'AI 对话' } },
    { id: 'ev_iso', node_kind: 'raw', column: 1, label: '独立原文', privacy_tier: 'local_only', degree: 2 },
    { id: 'mem_1', node_kind: 'memory', column: 2, label: '这是一个非常长的中文记忆标题用来验证截断与悬浮提示完整性', kind: 'preference', privacy_tier: 'shareable', degree: 2 },
    { id: 'dec_0', node_kind: 'decision', column: 2, label: '旧版架构决策', kind: 'decision', status: 'superseded', privacy_tier: 'shareable', degree: 1 },
    { id: 'dec_1', node_kind: 'decision', column: 2, label: '新版架构决策', kind: 'decision', status: 'active', privacy_tier: 'shareable', degree: 2 },
    { id: 'mem_iso', node_kind: 'memory', column: 2, label: '独立记忆', kind: 'fact', privacy_tier: 'local_only', degree: 1 },
  ],
  edges: [
    { id: 'e_ep1', src: 'ev_hub', dst: 'ep_1', edge_kind: 'in_episode' },
    { id: 'e_ep2', src: 'ev_iso', dst: 'ep_2', edge_kind: 'in_episode' },
    { id: 'e_g1', src: 'mem_1', dst: 'ev_hub', edge_kind: 'grounded_by' },
    { id: 'e_g2', src: 'dec_1', dst: 'ev_hub', edge_kind: 'grounded_by' },
    { id: 'e_g3', src: 'mem_iso', dst: 'ev_iso', edge_kind: 'grounded_by' },
    { id: 'e_sup', src: 'dec_0', dst: 'dec_1', edge_kind: 'supersedes' },
    { id: 'e_sh', src: 'mem_1', dst: 'dec_1', edge_kind: 'shared_evidence' },
  ],
};
const l1 = MG.computeLayout(flowGraph);
const l2 = MG.computeLayout(flowGraph);
if (JSON.stringify(l1.nodes.map((n) => [n.id, n.x, n.y])) !== JSON.stringify(l2.nodes.map((n) => [n.id, n.x, n.y]))) {
  throw new Error('Layout is not deterministic');
}
if (l1.columns.length !== 3) throw new Error('Expected 3 flow columns, got ' + l1.columns.length);
if (!l1.nodeMap.get('ev_hub').is_hub) throw new Error('Expected ev_hub to be marked is_hub');
const supEdge = l1.edges.find((e) => e.id === 'e_sup');
if (!supEdge || !supEdge.sameCol || !supEdge.directed) {
  throw new Error('Expected supersedes edge to be a directed same-column arc');
}

// 3. Connected path highlighting
const hl = MG.computeHighlightSet(l1, 'mem_1');
for (const must of ['mem_1', 'ev_hub', 'ep_1', 'dec_1']) {
  if (!hl.nodes.has(must)) throw new Error('Missing highlighted node: ' + must);
}
for (const mustNot of ['mem_iso', 'ev_iso', 'ep_2']) {
  if (hl.nodes.has(mustNot)) throw new Error('Unrelated node should not be highlighted: ' + mustNot);
}

// 4. Ego 4-column layout + SVG XSS escaping & CJK truncation
const egoGraph = {
  mode: 'ego',
  focus_id: 'mem_1',
  truncated: false,
  nodes: [
    { id: 'ep_1', node_kind: 'episode', column: 0, label: 'Ep 1', degree: 1 },
    { id: 'ev_hub', node_kind: 'raw', column: 1, label: 'Raw 1', degree: 2 },
    { id: 'mem_1', node_kind: 'memory', column: 2, label: 'Focus Mem', is_focus: true, degree: 2 },
    { id: 'dec_1', node_kind: 'decision', column: 3, label: 'Sibling Dec', degree: 1 },
  ],
  edges: [
    { id: 'e1', src: 'ev_hub', dst: 'ep_1', edge_kind: 'in_episode' },
    { id: 'e2', src: 'mem_1', dst: 'ev_hub', edge_kind: 'grounded_by' },
    { id: 'e3', src: 'mem_1', dst: 'dec_1', edge_kind: 'shared_evidence' },
  ],
};
const lEgo = MG.computeLayout(egoGraph);
if (lEgo.columns.length !== 4) throw new Error('Expected 4 ego columns');
if (lEgo.nodeMap.get('ep_1').x >= lEgo.nodeMap.get('ev_hub').x) throw new Error('Expected col 0 left of col 1');
if (lEgo.nodeMap.get('mem_1').x >= lEgo.nodeMap.get('dec_1').x) throw new Error('Expected focus col 2 left of col 3');

const svg = MG.buildSvgMarkup(l1, { selectedId: 'mem_1' });
if (svg.includes('<img ')) throw new Error('Unescaped HTML tag leaked into SVG markup');
if (!svg.includes('marker-end="url(#mg-arrow-supersedes)"')) throw new Error('Missing supersedes arrow marker');
if (!svg.includes('共享×2')) throw new Error('Missing shared hub pill in SVG');
if (!svg.includes('…')) throw new Error('Expected CJK truncation ellipsis for long title');

// 5. Episode-focus Ego-Graph column titles & defensive node_kind class escaping
const epEgoGraph = {
  mode: 'ego',
  focus_id: 'ep_1',
  truncated: false,
  nodes: [
    { id: 'ep_1', node_kind: 'episode', column: 0, label: 'Focused Ep', is_focus: true, degree: 1 },
    { id: 'ev_1', node_kind: 'raw', column: 1, label: 'Ep Raw', degree: 2 },
    { id: 'mem_1', node_kind: 'memory', column: 2, label: 'Derived Mem', degree: 1 },
  ],
  edges: [
    { id: 'ee1', src: 'ev_1', dst: 'ep_1', edge_kind: 'in_episode' },
    { id: 'ee2', src: 'mem_1', dst: 'ev_1', edge_kind: 'grounded_by' },
  ],
};
const lEpEgo = MG.computeLayout(epEgoGraph);
const epTitles = lEpEgo.columns.map((c) => c.title);
if (JSON.stringify(epTitles) !== JSON.stringify(['聚焦情景', '情景原文', '衍生记忆与决策'])) {
  throw new Error('Unexpected Episode-focus Ego column titles: ' + JSON.stringify(epTitles));
}
const xssKindLayout = MG.computeLayout({
  mode: 'flow',
  nodes: [{ id: 'bad_1', node_kind: 'memory" onclick="alert(1)', column: 2, label: 'Safe' }],
  edges: [],
});
const xssKindSvg = MG.buildSvgMarkup(xssKindLayout, {});
if (xssKindSvg.includes('onclick="alert(1)"')) {
  throw new Error('Unescaped node_kind leaked into class attribute');
}

// 6. Readable minimum zoom floor & clean framing (REC-194)
const egoFit = MG.computeFitTransform(lEgo, 540, 480, { selectedId: 'mem_1' });
if (egoFit.k < 0.80 || egoFit.k > 1.05) {
  throw new Error('Expected compact ego zoom floor >= 0.80, got ' + egoFit.k);
}
const bigNodes = [];
const bigEdges = [];
for (let i = 0; i < 30; i++) {
  bigNodes.push({ id: `ep_${i}`, node_kind: 'episode', column: 0, label: `Episode ${i}`, degree: 1 });
  bigNodes.push({ id: `ev_${i}`, node_kind: 'raw', column: 1, label: `Raw ${i}`, degree: 2 });
  bigNodes.push({ id: `mem_${i}`, node_kind: 'memory', column: 2, label: `Memory ${i}`, degree: 1 });
  bigEdges.push({ id: `be1_${i}`, src: `ev_${i}`, dst: `ep_${i}`, edge_kind: 'in_episode' });
  bigEdges.push({ id: `be2_${i}`, src: `mem_${i}`, dst: `ev_${i}`, edge_kind: 'grounded_by' });
}
const lBigFlow = MG.computeLayout({ mode: 'flow', nodes: bigNodes, edges: bigEdges });
const bigFit = MG.computeFitTransform(lBigFlow, 520, 520);
if (bigFit.k < 0.72) {
  throw new Error('Expected flow zoom floor >= 0.72 (never unreadable 35%-42%), got ' + bigFit.k);
}
if (bigFit.y !== 18) {
  throw new Error('Expected tall flow layout to anchor cleanly near top (y=18), got ' + bigFit.y);
}
"""

    res = subprocess.run([node_bin, "-e", script, graph_js_path], capture_output=True, text=True, timeout=15.0)
    assert res.returncode == 0, f"Pure layout test failed:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}"


def test_memory_graph_jsdom_interactive_flow_ego_breadcrumbs_toggles_and_deeplink(tmp_path: Path) -> None:
    node_bin = shutil.which("node")
    jsdom_dir = _find_jsdom_node_modules()
    assert node_bin, "node binary required for Memory Graph JSDOM smoke test"
    assert jsdom_dir is not None, "jsdom package required under extensions/browser/node_modules"

    wb_html = _render_workbench_html()
    now_ms = 1_765_000_000_000
    xss_payload = '<img src=x onerror="window.__graphXss=1">'

    atlas_payload = {
        "user_profile": {"profile_key": "self", "static_traits": ["Calm UI"], "dynamic_focus": []},
        "project_profiles": {
            "alpha-core": {"project": "alpha-core", "display_name": "Alpha Core", "summary": "Local engine"}
        },
        "memories": [
            {
                "id": "mem_1",
                "artifact_type": "memory",
                "kind": "preference",
                "kind_label": "偏好",
                "title": f"Calm provenance graph {xss_payload}",
                "body": "Deterministic SVG graph with zero jitter.",
                "project": "alpha-core",
                "scope": "project",
                "privacy_tier": "shareable",
                "trust_level": "user_direct",
                "status": "active",
                "active": True,
                "evidence_count": 1,
                "evidence_sources": ["ai_chat"],
                "shared_evidence_count": 1,
                "updated_at": now_ms - 1_000,
            },
            {
                "id": "mem_iso",
                "artifact_type": "memory",
                "kind": "fact",
                "kind_label": "事实",
                "title": "Isolated fact",
                "body": "Independent background note.",
                "project": "alpha-core",
                "scope": "project",
                "privacy_tier": "shareable",
                "status": "active",
                "active": True,
                "evidence_count": 1,
                "evidence_sources": ["voice"],
                "shared_evidence_count": 0,
                "updated_at": now_ms - 2_000,
            },
        ],
        "decisions": [
            {
                "id": "dec_1",
                "artifact_type": "decision",
                "kind": "decision",
                "kind_label": "决策",
                "topic": "Adopt pure SVG DAG",
                "title": "Adopt pure SVG DAG",
                "statement": "Use zero-dependency pure inline SVG for REC-150.",
                "body": "Use zero-dependency pure inline SVG for REC-150.",
                "project": "alpha-core",
                "status": "active",
                "active": True,
                "privacy_tier": "shareable",
                "evidence_count": 1,
                "evidence_sources": ["ai_chat"],
                "shared_evidence_count": 1,
                "updated_at": now_ms - 500,
            }
        ],
        "facets": {"by_project": {"alpha-core": 3}, "by_kind": {}, "by_source": {}, "by_privacy": {}},
        "summary": {"active_memories": 2, "active_decisions": 1, "total_artifacts": 3},
        "source_labels": {"ai_chat": "AI 对话", "voice": "语音记录"},
    }

    flow_graph = {
        "mode": "flow",
        "focus_id": None,
        "truncated": True,
        "nodes": [
            {
                "id": "ep_1",
                "node_kind": "episode",
                "column": 0,
                "label": "Graph architecture review",
                "sublabel": "Reviewed pure SVG vs Canvas",
                "project": "alpha-core",
                "privacy_tier": "shareable",
                "status": "curated",
                "degree": 1,
                "is_focus": False,
                "meta": {"summary": "Reviewed pure SVG vs Canvas", "t_start": now_ms - 60_000, "t_end": now_ms - 10_000},
            },
            {
                "id": "ev_hub",
                "node_kind": "raw",
                "column": 1,
                "label": f"Shared raw decision quote {xss_payload}",
                "sublabel": "AI 对话",
                "project": "alpha-core",
                "kind": "ai_chat",
                "privacy_tier": "shareable",
                "status": "active",
                "degree": 3,
                "is_focus": False,
                "meta": {"source_label": "AI 对话", "owner_count": 2, "is_shared_hub": True},
            },
            {
                "id": "ev_iso",
                "node_kind": "raw",
                "column": 1,
                "label": "Voice memo snippet",
                "sublabel": "语音记录",
                "project": "alpha-core",
                "kind": "voice",
                "privacy_tier": "shareable",
                "status": "active",
                "degree": 1,
                "is_focus": False,
                "meta": {"source_label": "语音记录", "owner_count": 1},
            },
            {
                "id": "mem_1",
                "node_kind": "memory",
                "column": 2,
                "label": f"Calm provenance graph {xss_payload}",
                "sublabel": "alpha-core",
                "project": "alpha-core",
                "kind": "preference",
                "privacy_tier": "shareable",
                "status": "active",
                "degree": 2,
                "is_focus": False,
                "meta": {},
            },
            {
                "id": "dec_1",
                "node_kind": "decision",
                "column": 2,
                "label": "Adopt pure SVG DAG",
                "sublabel": "alpha-core",
                "project": "alpha-core",
                "kind": "decision",
                "privacy_tier": "shareable",
                "status": "active",
                "degree": 2,
                "is_focus": False,
                "meta": {},
            },
            {
                "id": "mem_iso",
                "node_kind": "memory",
                "column": 2,
                "label": "Isolated fact",
                "sublabel": "alpha-core",
                "project": "alpha-core",
                "kind": "fact",
                "privacy_tier": "shareable",
                "status": "active",
                "degree": 1,
                "is_focus": False,
                "meta": {},
            },
        ],
        "edges": [
            {"id": "edge_ep1", "src": "ev_hub", "dst": "ep_1", "edge_kind": "in_episode", "weight": 1, "label": ""},
            {"id": "edge_g1", "src": "mem_1", "dst": "ev_hub", "edge_kind": "grounded_by", "weight": 1, "label": ""},
            {"id": "edge_g2", "src": "dec_1", "dst": "ev_hub", "edge_kind": "grounded_by", "weight": 1, "label": ""},
            {"id": "edge_g3", "src": "mem_iso", "dst": "ev_iso", "edge_kind": "grounded_by", "weight": 1, "label": ""},
            {"id": "edge_sh", "src": "mem_1", "dst": "dec_1", "edge_kind": "shared_evidence", "weight": 1, "label": "1 raw"},
        ],
        "stats": {
            "total_nodes": 6,
            "total_edges": 5,
            "artifacts": 3,
            "raw_events": 2,
            "episodes": 1,
            "shared_raw_hubs": 1,
            "query_ms": 1.2,
        },
    }

    ego_mem_1 = {
        "mode": "ego",
        "focus_id": "mem_1",
        "truncated": False,
        "nodes": [
            {**flow_graph["nodes"][0], "column": 0},
            {**flow_graph["nodes"][1], "column": 1},
            {**flow_graph["nodes"][3], "column": 2, "is_focus": True},
            {**flow_graph["nodes"][4], "column": 3},
        ],
        "edges": [
            flow_graph["edges"][0],
            flow_graph["edges"][1],
            flow_graph["edges"][4],
        ],
        "stats": {"total_nodes": 4, "total_edges": 3, "artifacts": 2, "raw_events": 1, "episodes": 1, "shared_raw_hubs": 1, "query_ms": 0.7},
    }

    ego_dec_1 = {
        "mode": "ego",
        "focus_id": "dec_1",
        "truncated": False,
        "nodes": [
            {**flow_graph["nodes"][0], "column": 0},
            {**flow_graph["nodes"][1], "column": 1},
            {**flow_graph["nodes"][4], "column": 2, "is_focus": True},
            {**flow_graph["nodes"][3], "column": 3},
        ],
        "edges": [
            flow_graph["edges"][0],
            flow_graph["edges"][2],
            flow_graph["edges"][4],
        ],
        "stats": {"total_nodes": 4, "total_edges": 3, "artifacts": 2, "raw_events": 1, "episodes": 1, "shared_raw_hubs": 1, "query_ms": 0.6},
    }

    prov_by_id = {
        "mem_1": {
            "target_kind": "memory",
            "target_id": "mem_1",
            "target": atlas_payload["memories"][0],
            "evidence_groups": [
                {
                    "episode_id": "ep_1",
                    "title": "Graph architecture review",
                    "primary_source": "ai_chat",
                    "primary_source_label": "AI 对话",
                    "status": "curated",
                    "events": [
                        {
                            "raw_id": "ev_hub",
                            "id": "ev_hub",
                            "source": "ai_chat",
                            "source_label": "AI 对话",
                            "title": "Shared raw decision quote",
                            "body_preview": "We should use zero-dependency inline SVG.",
                            "privacy_tier": "shareable",
                            "shared_by_count": 1,
                            "exchange_window": [],
                        }
                    ],
                }
            ],
            "shared_artifacts": [],
            "supersession_chain": [],
        },
        "dec_1": {
            "target_kind": "decision",
            "target_id": "dec_1",
            "target": atlas_payload["decisions"][0],
            "evidence_groups": [],
            "shared_artifacts": [],
            "supersession_chain": [],
        },
        "ev_hub": {
            "target_kind": "raw",
            "target_id": "ev_hub",
            "target": {
                "id": "ev_hub",
                "raw_id": "ev_hub",
                "source": "ai_chat",
                "source_label": "AI 对话",
                "title": "Shared raw decision quote",
                "body_preview": "We should use zero-dependency inline SVG.",
                "privacy_tier": "shareable",
                "t_start": now_ms - 30_000,
            },
            "episode": {"episode_id": "ep_1", "title": "Graph architecture review"},
            "derived_memories": [atlas_payload["memories"][0]],
            "derived_decisions": [atlas_payload["decisions"][0]],
            "derived_count": 2,
            "l1_links": [],
        },
    }

    payload_path = tmp_path / "graph_dom_payload.json"
    payload_path.write_text(
        json.dumps(
            {
                "html": wb_html,
                "atlas": atlas_payload,
                "flow_graph": flow_graph,
                "ego_graphs": {"mem_1": ego_mem_1, "dec_1": ego_dec_1},
                "provenance": prov_by_id,
            }
        ),
        encoding="utf-8",
    )

    dom_script = r"""
const { JSDOM } = require('jsdom');
const fs = require('fs');
const fixture = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

(async () => {
  const errs = [];
  const graphFetches = [];

  const dom = new JSDOM(fixture.html, {
    url: 'http://127.0.0.1:8765/',
    runScripts: 'dangerously',
    beforeParse(win) {
      win.matchMedia = () => ({ matches: false, addListener() {}, removeListener() {} });
      win.requestAnimationFrame = (cb) => setTimeout(cb, 0);
      win.fetch = async (url) => {
        const u = String(url);
        if (u.startsWith('/api/v2/md-memory/index')) return { ok: true, status: 200, json: async () => ({ enabled: false }) };
        if (u.startsWith('/api/memory/atlas')) {
          return { ok: true, status: 200, json: async () => fixture.atlas };
        }
        if (u.startsWith('/api/memory/graph')) {
          graphFetches.push(u);
          const sp = new win.URLSearchParams(u.split('?')[1] || '');
          const mode = sp.get('mode') || 'flow';
          const fid = sp.get('focus_id') || '';
          const payload = mode === 'ego' && fixture.ego_graphs[fid]
            ? fixture.ego_graphs[fid]
            : fixture.flow_graph;
          return { ok: true, status: 200, json: async () => payload };
        }
        if (u.startsWith('/api/memory/provenance/')) {
          const id = decodeURIComponent(u.split('/api/memory/provenance/')[1].split('?')[0]);
          const data = fixture.provenance[id] || { target: null, evidence_groups: [], shared_artifacts: [], supersession_chain: [] };
          return { ok: true, status: 200, json: async () => data };
        }
        return { ok: true, status: 200, json: async () => ({ items: [], channels: [], plugins: [], summary: {} }) };
      };
      win.addEventListener('error', (e) => errs.push(String(e.error || e.message)));
      win.addEventListener('unhandledrejection', (e) => errs.push(String(e.reason)));
    },
  });

  const tick = (ms = 70) => new Promise((r) => setTimeout(r, ms));
  await tick(120);

  const doc = dom.window.document;
  const tabEl = doc.getElementById('tab-memory');

  // 1. Open memory tab -> switch to 活跃项目 (dec_1 auto-selected) -> open Graph via right sheet 关系图 button -> MUST focus dec_1 in ego mode!
  dom.window.eval('switchTab("memory");');
  await tick(120);
  tabEl.querySelector('[data-ma-action="set-lens"][data-value="projects"]')?.click();
  await tick(60);

  const initialSelId = dom.window.eval('STATE.memSelectedId');
  const graphPivotBtn = tabEl.querySelector('.ma-detail-actions [data-ma-action="open-graph-ego"]');
  if (!graphPivotBtn) throw new Error('Missing enabled 关系图 button on right editorial sheet');
  graphPivotBtn.click();
  await tick(120);

  if (!graphFetches.some((u) => u.includes('mode=ego') && u.includes('focus_id=' + encodeURIComponent(initialSelId)) && u.includes('include_entities=false') && u.includes('include_l1_links=false'))) {
    throw new Error('Expected default graph open to auto-focus active Tree item (' + initialSelId + ') in ego mode: ' + JSON.stringify(graphFetches));
  }
  if (dom.window.eval('STATE.maGraphMode') !== 'ego' || dom.window.eval('STATE.maGraphFocusId') !== initialSelId) {
    throw new Error('Expected STATE to default to ego focused on ' + initialSelId);
  }
  if (tabEl.querySelector('.mg-banner') || tabEl.querySelector('.mg-hint-txt')) {
    throw new Error('Verbose .mg-banner or .mg-hint-txt must not be rendered');
  }
  if (!tabEl.querySelector('.mg-mode-seg [data-ma-action="graph-focus-ego"].on')) {
    throw new Error('Expected 聚焦 segmented button active on initial graph load');
  }
  if (!tabEl.querySelector('.ma-center-tag')) {
    throw new Error('Expected subtle 当前中心 indicator in right pane when selected item is already graph center');
  }

  // 2. Explicitly switch to 全局 (flow) mode -> mounts all 6 flow nodes, zero verbose banners
  const flowBtn = tabEl.querySelector('[data-ma-action="graph-flow"]');
  if (!flowBtn) throw new Error('Missing 全局 segmented button in graph toolbar');
  flowBtn.click();
  await tick(120);

  if (!graphFetches.some((u) => u.includes('mode=flow') && u.includes('include_entities=false') && u.includes('include_l1_links=false'))) {
    throw new Error('Expected flow graph fetch after clicking 全局: ' + JSON.stringify(graphFetches));
  }
  const svg = tabEl.querySelector('svg.mg-svg');
  if (!svg) throw new Error('Inline SVG graph did not mount');
  if (svg.querySelectorAll('.mg-node').length !== 6) throw new Error('Expected 6 SVG nodes in flow mode');
  if (tabEl.querySelector('.mg-banner') || tabEl.innerHTML.includes('已聚焦核心')) {
    throw new Error('Truncated verbose banner must be removed in REC-194');
  }
  if (!svg.innerHTML.includes('共享×2')) throw new Error('Missing shared hub badge on ev_hub');

  // XSS check
  if (dom.window.__graphXss !== undefined) throw new Error('Graph XSS executed!');
  if (tabEl.querySelectorAll('img[onerror]').length > 0) throw new Error('Injected img[onerror] inside #tab-memory');

  // 3. Hover path dimming
  const mem1Node = svg.querySelector('.mg-node[data-node-id="mem_1"]');
  mem1Node.dispatchEvent(new dom.window.MouseEvent('mouseover', { bubbles: true }));
  const isoNode = svg.querySelector('.mg-node[data-node-id="mem_iso"]');
  const hubNode = svg.querySelector('.mg-node[data-node-id="ev_hub"]');
  if (!hubNode.classList.contains('is-lit') || !isoNode.classList.contains('is-dimmed')) {
    throw new Error('Hover path highlight/dimming failed');
  }
  mem1Node.dispatchEvent(new dom.window.MouseEvent('mouseout', { bubbles: true }));
  if (isoNode.classList.contains('is-dimmed')) throw new Error('Mouseout did not clear dimming');

  // 4. Single-click episode & raw SVG nodes -> right drawer syncs
  svg.querySelector('.mg-node[data-node-id="ep_1"]').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
  await tick(50);
  if (!tabEl.querySelector('.ma-detail-col').innerHTML.includes('该情景衍生的记忆与决策')) {
    throw new Error('Episode drawer did not sync on episode SVG node click');
  }
  tabEl.querySelector('svg.mg-svg .mg-node[data-node-id="ev_hub"]').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
  await tick(90);
  if (!tabEl.querySelector('.ma-detail-col').innerHTML.includes('由此原文衍生出的记忆与决策')) {
    throw new Error('Reverse provenance drawer did not sync on raw SVG node click');
  }

  // 5. Double-click SVG node -> Ego-Graph + breadcrumb + hash #memory/focus/mem_1
  tabEl.querySelector('svg.mg-svg .mg-node[data-node-id="mem_1"]').dispatchEvent(new dom.window.MouseEvent('dblclick', { bubbles: true }));
  await tick(100);
  if (dom.window.location.hash !== '#memory/focus/mem_1') {
    throw new Error('Expected hash #memory/focus/mem_1, got ' + dom.window.location.hash);
  }
  if (!tabEl.querySelector('[data-ma-action="graph-flow"]')) {
    throw new Error('Missing 全局 button in ego mode');
  }

  // Pivot to dec_1 -> verify compact ← 返回 pill appears and returns to mem_1
  tabEl.querySelector('svg.mg-svg .mg-node[data-node-id="dec_1"]').dispatchEvent(new dom.window.MouseEvent('dblclick', { bubbles: true }));
  await tick(100);
  if (dom.window.location.hash !== '#memory/focus/dec_1') {
    throw new Error('Expected hash #memory/focus/dec_1, got ' + dom.window.location.hash);
  }
  const backBtn = tabEl.querySelector('[data-ma-action="graph-back"]');
  if (!backBtn) throw new Error('Missing ← 返回 pill after pivoting to secondary node');
  backBtn.click();
  await tick(100);
  if (dom.window.location.hash !== '#memory/focus/mem_1') {
    throw new Error('Breadcrumb back did not return to mem_1: ' + dom.window.location.hash);
  }

  // 6. Opt-in semantic toggles inside compact 连线 ▾ popover & zoom controls
  const edgePopBtn = tabEl.querySelector('[data-ma-action="toggle-graph-edge-pop"]');
  if (!edgePopBtn) throw new Error('Missing compact 连线 ▾ popover button');
  edgePopBtn.click();
  const entToggle = tabEl.querySelector('.mg-edge-pop [data-ma-action="toggle-graph-entities"]');
  if (!entToggle) throw new Error('Missing 共享实体 toggle inside 连线 popover');
  entToggle.click();
  await tick(80);
  const l1Toggle = tabEl.querySelector('.mg-edge-pop [data-ma-action="toggle-graph-l1"]');
  if (!l1Toggle) throw new Error('Missing 原文锚点 toggle inside 连线 popover');
  l1Toggle.click();
  await tick(80);
  if (!graphFetches.some((u) => u.includes('include_entities=true') && u.includes('include_l1_links=true'))) {
    throw new Error('Semantic toggles did not pass include_entities=true & include_l1_links=true');
  }
  if (!tabEl.querySelector('.mg-legend').innerHTML.includes('共享实体') || !tabEl.querySelector('.mg-legend').innerHTML.includes('原文锚点')) {
    throw new Error('Legend missing active semantic edge entries');
  }
  const vpBefore = tabEl.querySelector('.mg-viewport').getAttribute('transform');
  tabEl.querySelector('[data-ma-action="graph-zoom-in"]').click();
  const vpAfter = tabEl.querySelector('.mg-viewport').getAttribute('transform');
  if (vpBefore === vpAfter) throw new Error('Zoom-in button did not update SVG viewport transform');
  tabEl.querySelector('[data-ma-action="graph-fit"]').click();

  // 7. Return to memory lenses, select dec_1, and open 关系图 -> MUST follow dec_1 into ego mode!
  tabEl.querySelector('[data-ma-action="set-view-mode"][data-value="tree"]').click();
  await tick(60);
  tabEl.querySelector('[data-ma-action="set-lens"][data-value="projects"]')?.click();
  await tick(40);
  const decLeaf = tabEl.querySelector('.ma-leaf[data-id="dec_1"]');
  if (!decLeaf) throw new Error('Missing dec_1 leaf in 活跃项目 rail');
  decLeaf.click();
  await tick(60);
  tabEl.querySelector('.ma-detail-actions [data-ma-action="open-graph-ego"][data-id="dec_1"]').click();
  await tick(100);
  if (dom.window.eval('STATE.maGraphMode') !== 'ego' || dom.window.eval('STATE.maGraphFocusId') !== 'dec_1') {
    throw new Error('Opening 关系图 from dec_1 did not enter ego mode on dec_1');
  }
  // Also verify mem_1 关系图 pivot button works cleanly
  tabEl.querySelector('[data-ma-action="set-view-mode"][data-value="tree"]').click();
  await tick(60);
  tabEl.querySelector('.ma-leaf[data-id="mem_1"]').click();
  await tick(60);
  const detailGraphBtn = tabEl.querySelector('.ma-detail-actions [data-ma-action="open-graph-ego"][data-id="mem_1"]');
  if (!detailGraphBtn) throw new Error('Missing 关系图 pivot button in detail header for mem_1');
  detailGraphBtn.click();
  await tick(100);
  if (dom.window.eval('STATE.maViewMode') !== 'graph' || dom.window.eval('STATE.maGraphFocusId') !== 'mem_1') {
    throw new Error('Detail header 关系图 button did not open Ego-Graph on mem_1');
  }

  // 7. Hash deep-link #memory/focus/mem_1 from another tab
  dom.window.eval('switchTab("today");');
  await tick(40);
  dom.window.location.hash = '#memory/focus/mem_1';
  dom.window.dispatchEvent(new dom.window.HashChangeEvent('hashchange', {
    oldURL: 'http://127.0.0.1:8765/#today',
    newURL: 'http://127.0.0.1:8765/#memory/focus/mem_1',
  }));
  await tick(140);
  if (dom.window.eval('STATE.tab') !== 'memory' || dom.window.eval('STATE.maViewMode') !== 'graph' || dom.window.eval('STATE.maGraphFocusId') !== 'mem_1') {
    throw new Error('Hash deep-link #memory/focus/mem_1 failed: ' + JSON.stringify({
      tab: dom.window.eval('STATE.tab'),
      view: dom.window.eval('STATE.maViewMode'),
      focus: dom.window.eval('STATE.maGraphFocusId'),
    }));
  }

  // 8. Privacy / redaction switches inside filter popover must clear stale SVG graph state immediately
  if (!tabEl.querySelector('svg.mg-svg')) {
    throw new Error('Expected mounted SVG before privacy switch check');
  }
  tabEl.querySelector('[data-ma-action="toggle-filter-popover"]').click();
  const redactBtn = tabEl.querySelector('[data-ma-action="toggle-redact"]');
  redactBtn.click();
  // Synchronously right after click, stale graph data & SVG nodes must already be cleared
  if (dom.window.eval('STATE.maGraphData') !== null) {
    throw new Error('Expected STATE.maGraphData to be cleared synchronously on toggle-redact');
  }
  if (tabEl.querySelector('svg.mg-svg')) {
    throw new Error('Expected stale SVG canvas to be cleared immediately on toggle-redact');
  }
  await tick(120);
  if (!graphFetches.some((u) => u.includes('redact_preview=true'))) {
    throw new Error('Expected graph refetch with redact_preview=true');
  }

  if (!tabEl.querySelector('[data-ma-action="set-privacy"][data-value="agent"]')) {
    tabEl.querySelector('[data-ma-action="toggle-filter-popover"]').click();
  }
  const privAgentBtn = tabEl.querySelector('[data-ma-action="set-privacy"][data-value="agent"]');
  privAgentBtn.click();
  if (dom.window.eval('STATE.maGraphData') !== null || tabEl.querySelector('svg.mg-svg')) {
    throw new Error('Expected stale SVG graph state to clear immediately on set-privacy');
  }
  await tick(120);
  if (!graphFetches.some((u) => u.includes('privacy=agent'))) {
    throw new Error('Expected graph refetch with privacy=agent');
  }
  if (dom.window.eval('_maInferKindFromId("src:dev.session")') !== 'source') {
    throw new Error('Expected _maInferKindFromId to recognize src:<source> synthetic cluster IDs');
  }

  if (errs.length) {
    console.error('JSDOM runtime errors:', errs);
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
    assert res.returncode == 0, f"Memory Graph JSDOM test failed:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}"
