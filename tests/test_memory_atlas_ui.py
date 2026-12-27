"""UI, JSDOM, and XSS smoke tests for Memory Atlas frontend (REC-149)."""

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


def test_memory_atlas_module_registered_syntax_and_hygiene(tmp_path: Path) -> None:
    assert "memory_atlas.js" in _WORKBENCH_JS_MODULES
    atlas_js = _ASSETS_DIR / "memory_atlas.js"
    debug_js = _ASSETS_DIR / "debug.js"
    wb_css = _ASSETS_DIR / "workbench.css"

    assert atlas_js.is_file()
    atlas_src = atlas_js.read_text(encoding="utf-8")
    debug_src = debug_js.read_text(encoding="utf-8")
    css_src = wb_css.read_text(encoding="utf-8")

    # REC-103: zero dynamic inline DOM event handlers in memory_atlas.js
    inline_ev = re.search(r"\bon(?:click|input|change|submit|keydown|keyup)\s*=", atlas_src, re.IGNORECASE)
    assert inline_ev is None, f"Unexpected inline event handler in memory_atlas.js: {inline_ev.group(0)!r}"

    # Legacy renderMemory removed from debug.js while developer fidelity ledger remains intact
    assert "function renderMemory(" not in debug_src
    assert "async function loadMemoryLibrary(" not in debug_src
    assert "function renderExchangeBlock(" in debug_src
    assert "function renderFidelityDebug(" in debug_src

    # Preserve engineering guard CSS rule, macOS titlebar clearance (L1), and scoped .ma-* rules
    assert ".hidden { display: none !important; }" in css_src
    assert ".ma-shell {" in css_src
    assert ".ma-tree {" in css_src
    assert ".ma-exchange {" in css_src
    assert "body.native-macos .ma-topbar { padding-top: 22px; }" in css_src
    assert "body.native-macos .ma-detail-col .detail-head { padding-top: 13px; }" in css_src

    # Node syntax check across all modular workbench JS assets
    if shutil.which("node"):
        for mod in _WORKBENCH_JS_MODULES:
            subprocess.run(["node", "--check", str(_ASSETS_DIR / mod)], check=True, timeout=10.0)

    # Modular asset serving check
    hub_dir = tmp_path / "hub_ma_ui"
    HubStore(hub_dir)
    client = TestClient(create_workbench_app(hub_dir))
    r_asset = client.get("/assets/memory_atlas.js")
    assert r_asset.status_code == 200
    assert "javascript" in r_asset.headers["content-type"]
    assert "ATLAS_KIND_CATALOG" in r_asset.text


def test_memory_atlas_jsdom_tree_provenance_interactions_and_xss_escape(tmp_path: Path) -> None:
    node_bin = shutil.which("node")
    jsdom_dir = _find_jsdom_node_modules()
    assert node_bin, "node binary required for Memory Atlas JSDOM smoke test"
    assert jsdom_dir is not None, "jsdom package required under extensions/browser/node_modules"

    wb_html = _render_workbench_html()
    now_ms = 1_765_000_000_000
    xss_img = '<img src=x onerror="window.__xss=1">'
    xss_script = '<script>window.__xss=2</script>'

    atlas_payload = {
        "user_profile": {
            "profile_key": "self",
            "static_traits": [
                f"Local-first architecture preference {xss_img}",
                "Evidence-gated memory curation",
            ],
            "dynamic_focus": [
                {
                    "text": f"Ship Memory Atlas phase 1 {xss_script}",
                    "project": "alpha-core",
                    "expires_at": now_ms + 7 * 86_400_000,
                }
            ],
            "updated_at": now_ms,
        },
        "project_profiles": {
            "alpha-core": {
                "project": "alpha-core",
                "display_name": "Alpha Core Engine",
                "summary": f"Core local memory engine {xss_img}",
                "repos": ["org/alpha-core"],
                "domains": ["alpha.example"],
            }
        },
        "memories": [
            {
                "id": "mem_pref_1",
                "kind": "preference",
                "title": f"Calm minimal layout {xss_img}",
                "body": f"Prefer generous spacing and neutral pills {xss_script}",
                "project": "alpha-core",
                "scope": "project",
                "privacy_tier": "shareable",
                "trust_level": "user_direct",
                "tags": ["design", "layout"],
                "evidence_count": 2,
                "evidence_sources": ["ai_chat", "voice"],
                "shared_evidence_count": 1,
                "episode_ids": ["ep_1"],
                "usage_count": 5,
                "expires_at": None,
                "decayed": False,
                "procedural": False,
                "needs_review": False,
                "manual_edited": False,
                "updated_at": now_ms - 1_000,
            },
            {
                "id": "mem_proc_2",
                "kind": "procedure",
                "title": "Run full guard suite before merge",
                "body": "Always run lint, syntax check, and pytest before merging branches.",
                "project": None,
                "scope": "global",
                "privacy_tier": "shareable",
                "trust_level": "curated_verified",
                "tags": ["qa"],
                "evidence_count": 1,
                "evidence_sources": ["ai_chat"],
                "shared_evidence_count": 0,
                "episode_ids": ["ep_2"],
                "usage_count": 3,
                "expires_at": None,
                "decayed": False,
                "procedural": True,
                "needs_review": False,
                "manual_edited": False,
                "updated_at": now_ms - 2_000,
            },
            {
                "id": "mem_dormant_3",
                "kind": "fact",
                "title": "Legacy cold cache note",
                "body": "Old configuration note unused for 45 days.",
                "project": "alpha-core",
                "scope": "project",
                "privacy_tier": "shareable",
                "trust_level": "curated_verified",
                "tags": ["legacy"],
                "evidence_count": 0,
                "evidence_sources": [],
                "usage_count": 0,
                "days_unused": 45,
                "is_dormant": True,
                "expires_at": None,
                "decayed": False,
                "procedural": False,
                "needs_review": False,
                "manual_edited": False,
                "updated_at": now_ms - 45 * 86_400_000,
            },
        ],
        "decisions": [
            {
                "id": "dec_arch_1",
                "topic": "Tree-first Memory Atlas layout",
                "statement": "Default to a multi-level tree with right-side provenance drawer.",
                "project": "alpha-core",
                "status": "active",
                "authority": "user_confirmed",
                "confidence": 0.95,
                "privacy_tier": "shareable",
                "trust_level": "user_direct",
                "superseded_by": None,
                "evidence_count": 1,
                "evidence_sources": ["ai_chat"],
                "shared_evidence_count": 1,
                "episode_ids": ["ep_1"],
                "valid_at": now_ms - 500,
                "updated_at": now_ms - 500,
            }
        ],
        "facets": {
            "by_project": {"alpha-core": 2},
            "by_kind": {"preference": 1, "procedure": 1, "decision": 1},
            "by_source": {"ai_chat": 3, "voice": 1},
            "by_privacy": {"shareable": 3, "local_only": 0},
        },
        "summary": {
            "active_memories": 2,
            "inactive_memories": 0,
            "active_decisions": 1,
            "inactive_decisions": 0,
            "total_memories": 2,
            "total_decisions": 1,
            "total_artifacts": 3,
        },
        "source_labels": {
            "ai_chat": "AI 对话",
            "voice": "语音记录",
        },
    }

    prov_mem_1 = {
        "target_kind": "memory",
        "target_id": "mem_pref_1",
        "target": atlas_payload["memories"][0],
        "evidence_groups": [
            {
                "episode_id": "ep_1",
                "title": f"Design architecture review {xss_img}",
                "summary": "Reviewed layout density and provenance display.",
                "status": "curated",
                "status_label": "已沉淀情景",
                "primary_source": "ai_chat",
                "primary_source_label": "AI 对话",
                "t_start": now_ms - 60_000,
                "t_end": now_ms - 10_000,
                "events": [
                    {
                        "raw_id": "ev_raw_1",
                        "id": "ev_raw_1",
                        "source": "ai_chat",
                        "source_label": "AI 对话",
                        "actor": "self",
                        "title": "Layout discussion turn",
                        "snippet": f"Use neutral category pills and calm spacing {xss_img}",
                        "body_preview": f"Use neutral category pills and calm spacing {xss_img}",
                        "t_start": now_ms - 30_000,
                        "privacy_tier": "shareable",
                        "shared_by_count": 1,
                        "truncated": True,
                        "exchange_window": [
                            {
                                "raw_id": "ev_raw_0",
                                "role": "prev_context",
                                "actor": "assistant",
                                "source": "ai_chat",
                                "t_start": now_ms - 40_000,
                                "quote": "Should categories use colored badges?",
                            },
                            {
                                "raw_id": "ev_raw_1",
                                "role": "cited",
                                "actor": "self",
                                "source": "ai_chat",
                                "t_start": now_ms - 30_000,
                                "quote": f"Use neutral category pills and calm spacing {xss_script}",
                            },
                            {
                                "raw_id": "ev_raw_2",
                                "role": "next_context",
                                "actor": "assistant",
                                "source": "ai_chat",
                                "t_start": now_ms - 20_000,
                                "quote": "Understood, reserving status colors for privacy only.",
                            },
                        ],
                    }
                ],
            }
        ],
        "shared_artifacts": [
            {
                "id": "dec_arch_1",
                "artifact_type": "decision",
                "kind": "decision",
                "kind_label": "决策",
                "title": "Tree-first Memory Atlas layout",
                "project": "alpha-core",
                "privacy_tier": "shareable",
                "match_type": "shared_raw",
                "shared_raw_ids": ["ev_raw_1"],
                "shared_episode_ids": ["ep_1"],
            }
        ],
        "supersession_chain": [],
    }

    prov_dec_1 = {
        "target_kind": "decision",
        "target_id": "dec_arch_1",
        "target": atlas_payload["decisions"][0],
        "evidence_groups": prov_mem_1["evidence_groups"],
        "shared_artifacts": [
            {
                "id": "mem_pref_1",
                "artifact_type": "memory",
                "kind": "preference",
                "kind_label": "偏好",
                "title": "Calm minimal layout",
                "project": "alpha-core",
                "privacy_tier": "shareable",
                "match_type": "shared_raw",
                "shared_raw_ids": ["ev_raw_1"],
                "shared_episode_ids": ["ep_1"],
            }
        ],
        "supersession_chain": [
            {
                "id": "dec_arch_0",
                "topic": "Tree-first Memory Atlas layout",
                "statement": "Initial flat list view.",
                "status": "superseded",
                "status_label": "已被取代",
                "valid_at": now_ms - 90_000,
                "superseded_by": "dec_arch_1",
                "relation": "predecessor",
                "is_current": False,
            },
            {
                "id": "dec_arch_1",
                "topic": "Tree-first Memory Atlas layout",
                "statement": "Default to a multi-level tree with right-side provenance drawer.",
                "status": "active",
                "status_label": "生效中",
                "valid_at": now_ms - 500,
                "superseded_by": None,
                "relation": "current",
                "is_current": True,
            },
        ],
    }

    prov_raw_1 = {
        "target_kind": "raw",
        "target_id": "ev_raw_1",
        "target": {
            "id": "ev_raw_1",
            "raw_id": "ev_raw_1",
            "source": "ai_chat",
            "source_label": "AI 对话",
            "title": "Layout discussion turn",
            "snippet": "Use neutral category pills and calm spacing",
            "body_preview": "Use neutral category pills and calm spacing",
            "privacy_tier": "shareable",
            "t_start": now_ms - 30_000,
            "truncated": False,
        },
        "episode": {
            "episode_id": "ep_1",
            "title": "Design architecture review",
        },
        "exchange_window": prov_mem_1["evidence_groups"][0]["events"][0]["exchange_window"],
        "derived_memories": [
            {
                "id": "mem_pref_1",
                "artifact_type": "memory",
                "kind": "preference",
                "kind_label": "偏好",
                "title": "Calm minimal layout",
                "project": "alpha-core",
            }
        ],
        "derived_decisions": [
            {
                "id": "dec_arch_1",
                "artifact_type": "decision",
                "kind": "decision",
                "kind_label": "决策",
                "title": "Tree-first Memory Atlas layout",
                "project": "alpha-core",
            }
        ],
        "derived_count": 2,
        "l1_links": [],
        "evidence_groups": [],
        "shared_artifacts": [],
        "supersession_chain": [],
    }

    prov_dec_0 = {
        "target_kind": "decision",
        "target_id": "dec_arch_0",
        "target": {
            "id": "dec_arch_0",
            "artifact_type": "decision",
            "kind": "decision",
            "kind_label": "决策",
            "topic": "Tree-first Memory Atlas layout",
            "title": "Tree-first Memory Atlas layout",
            "statement": "Initial flat list view.",
            "body": "Initial flat list view.",
            "project": "alpha-core",
            "status": "superseded",
            "status_label": "已被取代",
            "active": False,
            "superseded_by": "dec_arch_1",
            "privacy_tier": "shareable",
            "valid_at": now_ms - 90_000,
            "updated_at": now_ms - 90_000,
            "evidence_count": 1,
            "evidence_sources": ["ai_chat"],
        },
        "evidence_groups": prov_mem_1["evidence_groups"],
        "shared_artifacts": [],
        "supersession_chain": [
            {
                "id": "dec_arch_0",
                "topic": "Tree-first Memory Atlas layout",
                "statement": "Initial flat list view.",
                "status": "superseded",
                "status_label": "已被取代",
                "valid_at": now_ms - 90_000,
                "superseded_by": "dec_arch_1",
                "relation": "current",
                "is_current": True,
            },
            {
                "id": "dec_arch_1",
                "topic": "Tree-first Memory Atlas layout",
                "statement": "Default to a multi-level tree with right-side provenance drawer.",
                "status": "active",
                "status_label": "生效中",
                "valid_at": now_ms - 500,
                "superseded_by": None,
                "relation": "successor",
                "is_current": False,
            },
        ],
    }

    payload_path = tmp_path / "atlas_dom_payload.json"
    payload_path.write_text(
        json.dumps(
            {
                "html": wb_html,
                "atlas": atlas_payload,
                "provenance": {
                    "mem_pref_1": prov_mem_1,
                    "dec_arch_1": prov_dec_1,
                    "dec_arch_0": prov_dec_0,
                    "ev_raw_1": prov_raw_1,
                },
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
  const fetchLog = [];
  const annotatePayloads = [];
  const wakeCalls = [];

  const dom = new JSDOM(fixture.html, {
    url: 'http://127.0.0.1:8765/',
    runScripts: 'dangerously',
    beforeParse(win) {
      win.matchMedia = () => ({ matches: false, addListener() {}, removeListener() {} });
      win.requestAnimationFrame = (cb) => setTimeout(cb, 0);
      win.fetch = async (url, init) => {
        const u = String(url);
        fetchLog.push({ url: u, method: (init && init.method) || 'GET' });
        if (u.startsWith('/api/v2/md-memory/index')) return { ok: true, status: 200, json: async () => ({ enabled: false }) };
        if (u.startsWith('/api/memory/atlas')) {
          return { ok: true, status: 200, json: async () => fixture.atlas };
        }
        if (u.startsWith('/api/memory/provenance/')) {
          const id = decodeURIComponent(u.split('/api/memory/provenance/')[1].split('?')[0]);
          const data = fixture.provenance[id] || { target: null, episodes: [], shared_artifacts: [], supersession_chain: [] };
          return { ok: true, status: 200, json: async () => data };
        }
        if (u.startsWith('/api/memory/') && u.endsWith('/wake')) {
          wakeCalls.push(u);
          return { ok: true, status: 200, json: async () => ({ ok: true, id: 'mem_dormant_3', last_used_at: Date.now() }) };
        }
        if (u.startsWith('/api/timeline/memory/annotate')) {
          annotatePayloads.push(JSON.parse((init && init.body) || '{}'));
          return { ok: true, status: 200, json: async () => ({ ok: true }) };
        }
        if (u.startsWith('/api/channels/source/event/') && u.endsWith('/full')) {
          return { ok: true, status: 200, json: async () => ({ ok: true, text: 'UNREDACTED_RAW_SECRET_PAYLOAD_999' }) };
        }
        return { ok: true, status: 200, json: async () => ({ items: [], channels: [], plugins: [], summary: {} }) };
      };
      win.addEventListener('error', (e) => errs.push(String(e.error || e.message)));
      win.addEventListener('unhandledrejection', (e) => errs.push(String(e.reason)));
    },
  });

  const tick = (ms = 60) => new Promise((r) => setTimeout(r, ms));
  await tick(120);

  // 1. Switch to Memory tab -> defaults to Lens 1 (关于我) merging user_profile + active global memories
  dom.window.eval('switchTab("memory");');
  await tick(120);

  const doc = dom.window.document;
  const tabEl = doc.getElementById('tab-memory');
  const html = tabEl.innerHTML;

  if (tabEl.querySelector('.ma-profile-strip')) {
    throw new Error('Legacy stacked .ma-profile-strip banner must not render in Memory v2');
  }
  if (!tabEl.querySelector('[data-ma-action="set-lens"][data-value="about"].on')) {
    throw new Error('Expected 关于我 lens active by default');
  }
  const profToggle = tabEl.querySelector('[data-ma-action="toggle-about-profile"]');
  if (!profToggle || profToggle.getAttribute('aria-expanded') !== 'false') {
    throw new Error('Expected compact collapsible 长期画像 / 近期焦点 strip collapsed by default in 关于我 lens');
  }
  if (!profToggle.textContent.includes('长期画像') || !profToggle.textContent.includes('近期焦点')) {
    throw new Error('Missing 长期画像 / 近期焦点 summary label in compact profile strip');
  }
  profToggle.click();
  await tick(40);
  const expandedAboutHtml = tabEl.innerHTML;
  if (!expandedAboutHtml.includes('Local-first architecture preference')) {
    throw new Error('Missing static_traits inside expanded 关于我 compact profile strip');
  }
  if (!expandedAboutHtml.includes('Ship Memory Atlas phase 1')) {
    throw new Error('Missing dynamic_focus inside expanded 关于我 compact profile strip');
  }
  if (!html.includes('Run full guard suite before merge')) {
    throw new Error('Missing global memory in 关于我 rail');
  }
  if (!html.includes('常驻原则')) throw new Error('Missing procedure kind label');
  if (!tabEl.querySelector('[role="tree"]')) throw new Error('Missing ARIA role=tree');
  if (tabEl.querySelector('.ma-foot-id')) throw new Error('Raw DB UUID footer must not be rendered');

  // Verify XSS payloads were escaped (zero executed script, zero injected img/script inside #tab-memory)
  if (dom.window.__xss !== undefined) throw new Error('XSS executed!');
  if (tabEl.querySelectorAll('script').length > 0) throw new Error('Injected <script> found in #tab-memory');
  if (tabEl.querySelectorAll('img[onerror]').length > 0) throw new Error('Injected <img onerror> found in #tab-memory');

  // 2. Switch to Lens 2 (活跃项目) -> single horizontal project pill strip + flat 1-line rail
  tabEl.querySelector('[data-ma-action="set-lens"][data-value="projects"]').click();
  await tick(80);
  if (!tabEl.innerHTML.includes('Alpha Core Engine')) {
    throw new Error('Missing project display_name pill in 活跃项目 lens');
  }
  if (tabEl.querySelector('.mv2-rail .ma-subbranch')) {
    throw new Error('Active project rail must stay flat with zero nested sub-folders');
  }
  if (tabEl.querySelector('[data-id="mem_dormant_3"]')) {
    throw new Error('Dormant memory must stay out of 活跃项目 active rail');
  }

  // Select mem_pref_1 -> evidence MUST be collapsed by default!
  const memLeaf = tabEl.querySelector('[data-ma-action="select-item"][data-id="mem_pref_1"]');
  if (!memLeaf) throw new Error('mem_pref_1 rail item not found');
  memLeaf.click();
  await tick(100);

  if (tabEl.querySelector('.ma-detail-col [data-ma-action="nav-back"]')) {
    throw new Error('Orphan ← 返回 button must not appear after normal rail click');
  }
  if (tabEl.querySelector('.ma-detail-col .ma-ev-quote')) {
    throw new Error('Evidence quotes must stay collapsed by default before user clicks toggle');
  }
  const evToggle = tabEl.querySelector('[data-ma-action="toggle-evidence"][data-item-id="mem_pref_1"]');
  if (!evToggle || !evToggle.textContent.includes('查看 1 条对话原话')) {
    throw new Error('Expected collapsed-by-default 查看 N 条对话原话 toggle button');
  }

  // Expand evidence disclosure -> inspect grouped episode, ±1 context window, shared artifact, and /full
  evToggle.click();
  await tick(40);
  const drawerHtmlExpanded = tabEl.querySelector('.ma-detail-col').innerHTML;
  if (!drawerHtmlExpanded.includes('Design architecture review')) throw new Error('Missing grouped Episode title');
  if (!drawerHtmlExpanded.includes('查看关联 (1)')) throw new Error('Missing shared_by_count=1 inline link');
  if (!drawerHtmlExpanded.includes('共享同一原文的记忆')) throw new Error('Missing shared artifacts section');

  const winToggleBtn = tabEl.querySelector('[data-ma-action="toggle-window"][data-raw-id="ev_raw_1"]');
  if (!winToggleBtn) throw new Error('Expected 展开上下文 toggle button for ±1 window');
  winToggleBtn.click();
  await tick(30);
  const drawerHtml = tabEl.querySelector('.ma-detail-col').innerHTML;
  if (!drawerHtml.includes('Should categories use colored badges?')) throw new Error('Missing prev_context ±1 turn after expand');
  if (!drawerHtml.includes('Understood, reserving status colors for privacy only.')) throw new Error('Missing next_context ±1 turn after expand');

  // 2b. Expand raw full text in normal mode
  const fullBtn = tabEl.querySelector('[data-ma-action="load-raw-full"][data-raw-id="ev_raw_1"]');
  if (!fullBtn) throw new Error('Expected 展开全文 button for truncated evidence in normal mode');
  fullBtn.click();
  await tick(60);
  if (!tabEl.querySelector('.ma-detail-col').innerHTML.includes('UNREDACTED_RAW_SECRET_PAYLOAD_999')) {
    throw new Error('Full raw text did not render in normal mode');
  }

  // 3. Edit ONLY title and save -> verify REC-100 partial update preserves scope & project
  tabEl.querySelector('[data-ma-action="toggle-edit"]').click();
  await tick(30);
  doc.getElementById('ma_ed_title').value = 'Calm minimal layout v2';
  tabEl.querySelector('[data-ma-action="save-edit"]').click();
  await tick(80);
  if (annotatePayloads.length !== 1) throw new Error('Expected 1 annotate POST');
  if (annotatePayloads[0].title !== 'Calm minimal layout v2') throw new Error('Title not sent in annotate');
  if ('scope' in annotatePayloads[0] || 'project' in annotatePayloads[0]) {
    throw new Error('REC-100 violation: unchanged scope/project should not be sent: ' + JSON.stringify(annotatePayloads[0]));
  }

  // 4. Jump via shared artifact to dec_arch_1 -> verify Decision supersession chain renders
  const sharedBtn = tabEl.querySelector('.ma-related-row[data-id="dec_arch_1"]');
  if (!sharedBtn) throw new Error('Shared artifact button for dec_arch_1 not found');
  sharedBtn.click();
  await tick(100);
  const decHtml = tabEl.querySelector('.ma-detail-col').innerHTML;
  if (!decHtml.includes('决策演进链')) throw new Error('Missing supersession chain for decision');
  if (!decHtml.includes('Initial flat list view.')) throw new Error('Missing superseded decision predecessor');

  // 4b. Click superseded dec_arch_0 -> must NOT snap back
  const supBtn = tabEl.querySelector('.ma-chain-step[data-id="dec_arch_0"]');
  if (!supBtn) throw new Error('Superseded chain step dec_arch_0 not found');
  supBtn.click();
  await tick(100);
  const selAfterSup = dom.window.eval('STATE.maSelectedKey');
  if (selAfterSup !== 'decision:dec_arch_0') {
    throw new Error('Selection snapped back instead of showing superseded dec_arch_0: ' + selAfterSup);
  }
  const supDrawerHtml = tabEl.querySelector('.ma-detail-col').innerHTML;
  if (!supDrawerHtml.includes('Initial flat list view.') || !supDrawerHtml.includes('已被新版取代')) {
    throw new Error('Superseded decision drawer did not render dec_arch_0 target');
  }

  // 5. Expand dec_arch_0 evidence, inspect reverse provenance on ev_raw_1, and navigate back
  tabEl.querySelector('[data-ma-action="toggle-evidence"][data-item-id="dec_arch_0"]').click();
  await tick(40);
  const revBtn = tabEl.querySelector('[data-ma-action="inspect-raw"][data-raw-id="ev_raw_1"]');
  if (!revBtn) throw new Error('Reverse provenance button not found');
  revBtn.click();
  await tick(100);
  const rawHtml = tabEl.querySelector('.ma-detail-col').innerHTML;
  if (!rawHtml.includes('由此原文衍生出的记忆与决策')) throw new Error('Missing reverse provenance section');
  tabEl.querySelector('[data-ma-action="nav-back"]').click();
  await tick(60);

  // 6. Switch to Lens 3 (历史) -> verify dormant memory, 1-click wake POST /api/memory/{id}/wake, and redact_preview guard
  tabEl.querySelector('[data-ma-action="set-lens"][data-value="history"]').click();
  await tick(100);
  if (!tabEl.innerHTML.includes('Legacy cold cache note') || !tabEl.innerHTML.includes('45 天未用')) {
    throw new Error('Expected dormant item mem_dormant_3 with 45 天未用 label in 历史 lens');
  }
  const wakeBtn = tabEl.querySelector('[data-ma-action="wake-item"][data-id="mem_dormant_3"]');
  if (!wakeBtn) throw new Error('Missing 1-click 恢复 wake button in 历史 lens');
  wakeBtn.click();
  await tick(80);
  if (!wakeCalls.some((u) => u.includes('/api/memory/mem_dormant_3/wake'))) {
    throw new Error('Expected POST /api/memory/mem_dormant_3/wake call, got: ' + JSON.stringify(wakeCalls));
  }

  // Toggle Agent redact_preview in 历史 -> switch back to 活跃项目 -> verify cached unredacted /full text is purged & blocked
  const fullFetchCountBeforeRedact = fetchLog.filter((x) => x.url.endsWith('/full')).length;
  tabEl.querySelector('[data-ma-action="toggle-redact"]').click();
  await tick(100);
  const sawRedactFetch = fetchLog.some((x) => x.url.includes('/api/memory/atlas') && x.url.includes('redact_preview=true'));
  if (!sawRedactFetch) throw new Error('Expected redact_preview=true fetch on toggle');

  tabEl.querySelector('[data-ma-action="set-lens"][data-value="projects"]').click();
  await tick(80);
  if (!tabEl.querySelector('.ma-active-chip[data-filter="redact"]')) {
    throw new Error('Expected active inline chip for Agent 脱敏视角');
  }
  tabEl.querySelector('[data-ma-action="select-item"][data-id="mem_pref_1"]').click();
  await tick(80);
  const redactDrawerHtml = tabEl.querySelector('.ma-detail-col').innerHTML;
  if (redactDrawerHtml.includes('UNREDACTED_RAW_SECRET_PAYLOAD_999')) {
    throw new Error('Privacy leak: cached unredacted full text rendered under redact_preview!');
  }
  if (tabEl.querySelector('[data-ma-action="load-raw-full"]')) {
    throw new Error('Privacy leak: 展开全文 button still visible under redact_preview!');
  }
  await dom.window.eval('_maLoadRawFullText("ev_raw_1")');
  const fullFetchCountAfterRedact = fetchLog.filter((x) => x.url.endsWith('/full')).length;
  if (fullFetchCountAfterRedact !== fullFetchCountBeforeRedact) {
    throw new Error('Privacy leak: _maLoadRawFullText fetched /full while redact_preview=true!');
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
    assert res.returncode == 0, f"JSDOM test failed:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}"


def test_review_dialog_has_no_implicit_consent_or_html(tmp_path: Path) -> None:
    jsdom = _find_jsdom_node_modules()
    node = shutil.which("node")
    assert node and jsdom
    # Load only the real module under test. No requests to a running Workbench.
    probe = tmp_path / "profile-review.cjs"
    probe.write_text(
        r"""
const { JSDOM } = require("jsdom");
const assert = require("node:assert/strict");
const fs = require("fs");
const dom = new JSDOM("<body></body>", {runScripts: "outside-only"});
const w = dom.window;
w.HTMLDialogElement.prototype.showModal = function() { this.open = true; };
w.HTMLDialogElement.prototype.close = function() { this.open = false; this.dispatchEvent(new w.Event("close")); };
w.esc = s => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
w.STATE = { maPrivacy: "all" };
w.eval(fs.readFileSync(process.argv[2], "utf8"));
const injection = '</textarea><img src=x onerror="alert(0)">';
const data = {user_profile:{needs_review:true,static_traits:['old words']},
              project_profiles:{demo:{display_name:injection,needs_review:true}}};
const doc = w.document;
const submitted = [];
w.fetch = async (url, opts) => {
  if (opts.method === "POST") {
    submitted.push(JSON.parse(opts.body));
    return {ok:false,status:409,json:async () => ({detail:"changed"})};
  }
  return {ok:true,json:async () => ({
    can_confirm:true, fingerprint:"e".repeat(64),
    evidence:[{source:"voice",time:1,text:injection,project:injection}],
    project:"demo",project_mismatch:true,project_choices:["demo",injection],relative_dates:["昨天",injection],
    fields:[{label:"长期画像",value:injection}],
  })};
};
w.loadMemoryLibrary = async () => {};
w.showToast = () => {};
(async () => {
  const part = w._maPartitionData(data, [], data.project_profiles);
  assert.equal(part.profileTraits.length, 0);
  doc.body.innerHTML = w._maReviewNotice(data, data.project_profiles);
  assert.equal(doc.querySelectorAll("button").length, 2);
  await w._maOpenProfileReview(doc.querySelector("button[data-kind=self]"));
  assert.equal(doc.querySelector("img"), null);
  assert.equal(doc.querySelector("textarea").value, injection);
  const send = doc.querySelector("button[type=submit]");
  const check = doc.querySelector("input[type=checkbox]");
  assert(send.disabled);
  check.click();
  assert(!send.disabled);
  doc.querySelector("textarea").value = "corrected";
  doc.querySelector("textarea").dispatchEvent(new w.Event("input",{bubbles:true}));
  assert(send.disabled && !check.checked);
  assert.equal(submitted.length, 0);
  check.click();
  send.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(submitted, [{kind:"self",key:"self",fingerprint:"e".repeat(64),confirmed:true,values:["corrected"]}]);
  assert.equal(doc.querySelector("textarea"), null);
  assert(send.hidden);
  assert.equal(doc.querySelector(".ma-review-content").textContent, "changed");
  doc.querySelector("[data-close]").click();
  assert.equal(doc.querySelector("dialog"), null);
  data.proposal_review = {ids:["mem1","mem2"],count:2};
  w.STATE.memAtlas = data;
  doc.body.innerHTML = w._maProposalNotice(data);
  assert.equal(doc.querySelectorAll("[data-ma-action=review-proposal]").length, 1);
  await w._maOpenProfileReview(doc.querySelector("button[data-kind=memory]"));
  assert.equal(doc.querySelector("img"), null);
  assert.equal(doc.querySelector("textarea").value, injection);
  assert(doc.querySelector("button[type=submit]").disabled);
  assert(doc.querySelector(".ma-review-advice").textContent.includes("昨天"));
  const choose = doc.querySelector("[data-review-project]");
  assert.equal(choose.value, "demo");
  assert.equal(choose.options[1].textContent, injection);
  doc.querySelector("[data-next]").click();
  await new Promise(resolve => setImmediate(resolve));
  assert(doc.querySelector("h2").textContent.includes("2/2"));
  assert.equal(submitted.length, 1);
  const scope = doc.querySelector("[data-review-project]");
  const approve = doc.querySelector("button[type=submit]");
  const agreed = doc.querySelector("input[type=checkbox]");
  agreed.click();
  assert(!approve.disabled);
  scope.selectedIndex = 1;
  scope.dispatchEvent(new w.Event("input",{bubbles:true}));
  assert(!agreed.checked && approve.disabled && doc.querySelector("[data-next]").disabled);
  const discard = doc.querySelector("[data-discard]");
  discard.click();
  assert.equal(submitted.length, 1);
  doc.querySelector("textarea").dispatchEvent(new w.Event("input",{bubbles:true}));
  assert(doc.querySelector("[data-next]").disabled);
  assert.equal(discard.textContent,"放弃建议");
  discard.click();
  assert.equal(submitted.length, 1);
  discard.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(submitted[1],{key:"mem2",confirmed:false,dismiss:true,fingerprint:"e".repeat(64)});
  assert.equal(doc.querySelector("dialog"), null);
  w.STATE.maPrivacy = "agent";
  assert.equal(w._maProposalNotice(data), "");
  assert.equal(w._maReviewNotice(data, data.project_profiles), "");
  w.STATE.maPrivacy = "all";
  w.STATE.maRedactPreview = true;
  assert.equal(w._maProposalNotice(data), "");
  assert.equal(w._maReviewNotice(data, data.project_profiles), "");
  dom.window.close();
})().catch(e => {console.error(e);process.exitCode = 1;});
""",
        encoding="utf-8",
    )
    subprocess.run(
        [node, str(probe), str(_ASSETS_DIR / "memory_atlas.js")],
        env={**os.environ, "NODE_PATH": str(jsdom)}, check=True, timeout=12,
    )
