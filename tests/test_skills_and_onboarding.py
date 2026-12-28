"""Tests for Open Skills Library (Markdown Viewer / 1-Click Copy / Custom Import) & 4-Step Onboarding."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from context_eval.workbench import _render_workbench_html, create_workbench_app
from context_hub.curation_rules import BUILTIN_SKILL_IDS


def test_all_builtin_skills_bundled_in_sync() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    for sid in BUILTIN_SKILL_IDS:
        repo_f = repo_root / "skills" / sid / "SKILL.md"
        bundled_f = repo_root / "packages" / "hub" / "src" / "context_hub" / "bundled_skills" / sid / "SKILL.md"
        assert repo_f.is_file(), f"Missing repo skill: {repo_f}"
        assert bundled_f.is_file(), f"Missing bundled skill: {bundled_f}"
        assert repo_f.read_text(encoding="utf-8") == bundled_f.read_text(encoding="utf-8")


def test_open_skills_library_crud_security_and_download(tmp_path: Path) -> None:
    app = create_workbench_app(tmp_path, enable_plugin_scheduler=False)
    client = TestClient(app)

    # 1. List all built-in skills cleanly
    r_list = client.get("/api/v1/skills")
    assert r_list.status_code == 200
    data = r_list.json()
    assert data["ok"] is True
    assert data["builtin_count"] == len(BUILTIN_SKILL_IDS) == 5
    assert "audio-narrative" in BUILTIN_SKILL_IDS
    assert data["custom_count"] == 0
    ids = [it["id"] for it in data["items"]]
    assert ids == list(BUILTIN_SKILL_IDS)
    cur = next(it for it in data["items"] if it["id"] == "context-curator")
    assert "model_policy" in cur and len(cur["frontmatter_props"]) >= 2

    # 2. Create a user custom Skill (zero vendor lock-in)
    custom_md = "---\nname: weekly-digest\ndescription: Custom weekly product review\n---\n\n# Weekly Digest\n\n1. Recall recent decisions.\n"
    r_create = client.post("/api/v1/skills", json={"markdown": custom_md})
    assert r_create.status_code == 200
    assert r_create.json()["skill"]["id"] == "weekly-digest"
    assert r_create.json()["skill"]["kind"] == "custom"

    # Reject duplicate custom slug & built-in overwrite on POST create
    assert client.post("/api/v1/skills", json={"slug": "weekly-digest", "markdown": custom_md}).status_code == 400
    assert client.post("/api/v1/skills", json={"slug": "raw-memory", "markdown": custom_md}).status_code == 400

    # Reject path traversal & flag-like slugs
    assert client.post("/api/v1/skills", json={"slug": "../evil", "markdown": custom_md}).status_code == 400
    assert client.post("/api/v1/skills", json={"slug": "--bad", "markdown": custom_md}).status_code == 400

    # Reject malformed YAML frontmatter before saving (both PUT and slug-less POST)
    bad_yaml = "---\nname: broken\nmodel_policy: [unclosed\n---\n\n# Body\n"
    assert client.put("/api/v1/skills/context-curator", json={"markdown": bad_yaml}).status_code == 400
    assert not (tmp_path / "skills" / "context-curator" / "SKILL.md").exists()
    r_bad_post = client.post("/api/v1/skills", json={"markdown": bad_yaml})
    assert r_bad_post.status_code == 400
    assert "YAML" in r_bad_post.json()["detail"]

    # 3. Edit built-in Skill override + download + reset back to default
    edited_md = "---\nname: raw-memory\nversion: '1.1'\n---\n\n# Custom Recall Guide\n"
    r_put = client.put("/api/v1/skills/raw-memory", json={"markdown": edited_md})
    assert r_put.status_code == 200
    assert r_put.json()["skill"]["is_user_override"] is True

    stale = client.put("/api/v1/skills/raw-memory", json={"markdown": "# My edited draft", "expected_markdown": "older"})
    assert stale.status_code == 409
    fresh = client.put("/api/v1/skills/raw-memory", json={"markdown": edited_md, "expected_markdown": edited_md})
    assert fresh.status_code == 200
    r_dl = client.get("/api/v1/skills/raw-memory/download")
    assert r_dl.status_code == 200
    assert "text/markdown" in r_dl.headers["content-type"]
    assert r_dl.headers.get("x-content-type-options") == "nosniff"
    assert "raw-memory-SKILL.md" in r_dl.headers["content-disposition"]
    assert "# Custom Recall Guide" in r_dl.text

    # Built-in cannot be deleted, only reset
    assert client.delete("/api/v1/skills/raw-memory").status_code == 400
    r_reset = client.post("/api/v1/skills/raw-memory/reset")
    assert r_reset.status_code == 200
    assert r_reset.json()["skill"]["is_user_override"] is False

    # 4. Delete custom Skill cleanly
    r_del = client.delete("/api/v1/skills/weekly-digest")
    assert r_del.status_code == 200
    assert r_del.json()["deleted"] == "weekly-digest"
    absent = client.put("/api/v1/skills/weekly-digest", json={"markdown": "# Old draft text", "expected_markdown": "old"})
    assert absent.status_code == 409
    assert client.get("/api/v1/skills").json()["custom_count"] == 0


def test_onboarding_state_existing_user_guard_and_quick_intro(tmp_path: Path, monkeypatch) -> None:
    # Ensure host's own connected agents do not leak into isolated tmp_path test
    monkeypatch.setattr(
        "context_eval.workbench_skills_onboarding.get_agents_connect_status",
        lambda *_a, **_kw: {"connected_count": 0, "installed_count": 1, "clients": []},
    )
    app = create_workbench_app(tmp_path, enable_plugin_scheduler=False)
    client = TestClient(app)

    # 1. Brand-new empty user automatically sees onboarding (`should_auto_show: True`)
    st0 = client.get("/api/v1/onboarding/state").json()
    assert st0["ok"] is True
    assert st0["should_auto_show"] is True
    assert st0["completed"] is False
    assert st0["current_step"] == 1
    assert st0["summary"]["skills_count"] >= 4

    # 2. Progress step persistence
    p2 = client.post("/api/v1/onboarding/state", json={"current_step": 3}).json()
    assert p2["current_step"] == 3
    assert client.get("/api/v1/onboarding/state").json()["current_step"] == 3

    # 3. 20-second quick intro seeds real evidence-backed memories (empty body rejected)
    assert client.post("/api/v1/onboarding/quick-intro", json={}).status_code == 400
    qi = client.post(
        "/api/v1/onboarding/quick-intro",
        json={
            "role": "产品工程师",
            "preferences": "沟通直给结论，UI 改版先看可视化参考稿",
            "projects": "Raw Memory 本地记忆中枢",
        },
    )
    assert qi.status_code == 200
    qi_data = qi.json()
    assert qi_data["ok"] is True
    assert qi_data["created_count"] == 3
    titles = [m["title"] for m in qi_data["memories"]]
    assert titles == ["当前身份与关注方向", "协作与回答偏好", "当前重点推进项目"]
    for m in qi_data["memories"]:
        assert m["title"] != m["body"]

    # 4. Mid-flow fresh user (explicitly_saved=True) keeps should_auto_show=True until completing Step 4
    st1 = client.get("/api/v1/onboarding/state").json()
    assert st1["summary"]["active_memories"] >= 3
    assert st1["should_auto_show"] is True

    # 5. Explicitly marking completed persists cleanly and disables auto-show
    done = client.post("/api/v1/onboarding/state", json={"completed": True, "current_step": 4}).json()
    assert done["completed"] is True
    assert client.get("/api/v1/onboarding/state").json()["should_auto_show"] is False

    # 6. Pre-existing user (never saved onboarding state, already has connected agents) is never auto-interrupted
    existing_dir = tmp_path / "existing_user"
    monkeypatch.setattr(
        "context_eval.workbench_skills_onboarding.get_agents_connect_status",
        lambda *_a, **_kw: {"connected_count": 1, "installed_count": 1, "clients": []},
    )
    existing_client = TestClient(create_workbench_app(existing_dir, enable_plugin_scheduler=False))
    st_existing = existing_client.get("/api/v1/onboarding/state").json()
    assert st_existing["completed"] is True
    assert st_existing["should_auto_show"] is False


def test_skills_tab_structure_map_and_onboarding_ui_jsdom(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    jsdom_dir = repo_root / "extensions" / "browser" / "node_modules"
    if not (jsdom_dir / "jsdom").is_dir():
        common = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=repo_root, text=True, capture_output=True, check=True, timeout=5,
        )
        jsdom_dir = Path(common.stdout.strip()).parent / "extensions" / "browser" / "node_modules"
    assert (jsdom_dir / "jsdom").is_dir(), "Install jsdom with npm ci in extensions/browser"

    html = _render_workbench_html()
    html_path = tmp_path / "wb_skills_ob.html"
    html_path.write_text(html, encoding="utf-8")

    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const html = fs.readFileSync(process.argv[1], 'utf8');
const errs = [];
const dom = new JSDOM(html, {
  url: 'http://127.0.0.1:8765/#agents',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.localStorage.setItem('rawmemory_quickstart_dismissed_v1', '1');
    win.addEventListener('error', (e) => errs.push(String(e.message || e)));
    win.addEventListener('unhandledrejection', (e) => errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.fetch = mockFetch;
  },
});
const w = dom.window;
const skillWrites = [];
async function mockFetch(url, init = {}) {
  const u = String(url);
  if (u.includes('/api/v1/skills')) {
    if (init.method === 'PUT') {
      skillWrites.push([u, JSON.parse(init.body)]);
      return {ok:false,status:409,json:async()=>({detail:"文件已更改"})};
    }
    return {
      ok: true, status: 200,
      json: async () => ({
        ok: true,
        skills_dir: '/tmp/skills',
        builtin_count: 4,
        custom_count: 0,
        connected_clients: [{ id: 'antigravity', name: 'Antigravity' }],
        items: [
          {
            id: 'context-curator', name: 'context-curator', title: '记忆整理', summary: '目标驱动整理',
            version: '3.0', kind: 'builtin', is_user_override: false, can_reset: false, can_delete: false,
            rel_path: 'skills/context-curator/SKILL.md', source_path: '/tmp/skills/context-curator/SKILL.md',
            synced_clients: [{ id: 'antigravity', name: 'Antigravity' }],
            frontmatter_props: [
              { key: 'name', value: 'context-curator' },
              { key: 'description', value: 'Use `raw-memory` CLI (`recall`)' },
            ],
            body_markdown: '# Title\n\n> Safe quote\n\n1. **Rule** with `code` and <img src=x onerror=alert(1)> and [click](https://example.com/`x`)\n\n```bash\nraw-memory recall test\n```',
            raw_markdown: '---\nname: context-curator\n---\n# Title\n',
          },
          {
            id: 'raw-memory', name: 'raw-memory', title: 'AI 召回', summary: 'CLI Skill',
            version: '1.0', kind: 'builtin', is_user_override: false, can_reset: false, can_delete: false,
            rel_path: 'skills/raw-memory/SKILL.md', source_path: '/tmp/skills/raw-memory/SKILL.md',
            synced_clients: [], frontmatter_props: [], body_markdown: '# CLI', raw_markdown: '# CLI',
          },
        ],
      }),
    };
  }
  if (u.includes('/api/v1/onboarding/state')) {
    return {
      ok: true, status: 200,
      json: async () => ({
        ok: true, completed: false, dismissed: false, current_step: 1, should_auto_show: true,
        summary: { active_memories: 0, total_events: 5, ai_chat_events: 5, connected_agents: 0, skills_count: 4, curator_default_goal: '默认目标' },
      }),
    };
  }
  return { ok: true, status: 200, json: async () => ({}), text: async () => '{}' };
}

setTimeout(async () => {
  // REC-353/362: opening help must not replace the editor.
  w.eval('STATE').agents = { connected_count: 1, installed_count: 1, clients: [{ id: 'antigravity', name: 'Antigravity', installed: true, connected: true }], tools: [], visibility: {}, dream_status: {} };
  await w.loadSkillsLibrary(true);
  w._getChubState().tab = 'skills';
  w.renderAgents();
  const agEl = w.document.getElementById('tab-agents');
  const assert = require('node:assert/strict');
  assert.ok(!agEl.querySelector('.skc-file-details').open);
  assert.equal(agEl.querySelector('.skc-doc-actions').querySelectorAll('button').length, 2);
  assert.ok(agEl.querySelector('.skc-file-details [data-skc-action="sync-agents"]'));
  assert.ok(agEl.querySelector('.skc-file-details [data-skc-action="download-md"]'));
  const hasCopyBtn = agEl.textContent.includes('复制 Markdown');
  const hasCreateBtn = agEl.textContent.includes('+ 新建 / 导入');
  const hasLocalizedFmKey = agEl.textContent.includes('标识') && agEl.textContent.includes('用途说明');
  const hasInlineCodeInFm = Boolean(agEl.querySelector('.skc-fm-v code.skc-inline-code'));
  const hasXssImg = Boolean(agEl.querySelector('img[onerror]'));
  const hasCorruptAnchor = Boolean(agEl.querySelector('a[href*="<code"]'));
  const hasRenderedCode = Boolean(agEl.querySelector('.skc-code-pre'));

  agEl.querySelector('[data-mode="edit"]').click();
  const editor = agEl.querySelector('#skc_edit_ta');
  editor.value = '# Retain draft';
  editor.dispatchEvent(new w.Event('input', {bubbles:true}));
  agEl.querySelector('[data-ag-action="toggle-how"]').click();
  const dialog = w.document.querySelector('dialog.ag-how-card[open]');
  assert.ok(dialog && !agEl.contains(dialog));
  dialog.querySelector('button').click();
  assert.equal(agEl.querySelector('#skc_edit_ta'), editor);
  assert.ok(agEl.querySelector('[data-skill-id="raw-memory"]').disabled);
  assert.equal(agEl.querySelector('[data-skc-action="copy-markdown"]'), null);
  assert.equal(skillWrites.length, 0);
  await w.loadSkillsLibrary(true);
  assert.equal(agEl.querySelector('#skc_edit_ta').value, '# Retain draft');
  agEl.querySelector('[data-skc-action="save-edit"]').click();
  await new Promise(r=>setTimeout(r,20));
  assert.equal(skillWrites[0][0], '/api/v1/skills/context-curator');
  assert.ok(skillWrites[0][1].expected_markdown.includes('# Title'));
  assert.match(agEl.querySelector('[role=alert]').textContent, /文件已更改/);
  assert.equal(agEl.querySelector('#skc_edit_ta').value, '# Retain draft');
  agEl.querySelector('[data-mode="preview"]').click();
  agEl.querySelector('[data-skill-id="raw-memory"]').click();
  assert.equal(agEl.querySelector('.skc-doc-filename').textContent, 'raw-memory/SKILL.md');
  assert.equal(skillWrites.length, 1);
  agEl.querySelector('[data-skc-action="start-create"]').click();
  let pending;
  w.FileReader = class { readAsText() { pending = this; } };
  w.handleSkillsCenterFileChange({files:[{name:"sample.md"}]});
  agEl.querySelector('[data-skc-action="cancel-create"]').click();
  pending.result = "# late result";
  pending.onload();
  assert.equal(agEl.querySelector("#skc_create_ta"), null);
  assert.equal(agEl.querySelector('.skc-doc-filename').textContent, 'raw-memory/SKILL.md');

  // 2. Verify Onboarding 4-step overlay opens cleanly, toggles body.has-ob-open, & exposes Skills in Step 1, Step 3, Step 4
  await w.openOnboardingOverlay(1);
  const obEl = w.document.getElementById('onboardingOverlay');
  const obBodyClassOpen = w.document.body.classList.contains('has-ob-open');
  const obHasBrandSvg = Boolean(obEl.querySelector('.ob-brand-pill svg'));
  const obStep1HasSkill = obEl.textContent.includes('SKILL.md');
  w.setOnboardingStep(3);
  assert.match(obEl.textContent, /手动接入.*按需查阅.*模型服务.*随时断开/);
  const obStep3HasCopySkill = Boolean(obEl.querySelector('[data-ob-action="copy-skill"]'));
  w.setOnboardingStep(4);
  const obStep4HasExtract = Boolean(obEl.querySelector('[data-ob-action="run-first-extract"]'));
  w.closeOnboardingOverlay(false);
  const obBodyClassClosed = !w.document.body.classList.contains('has-ob-open');
  // A second window dismissed setup between the boot check and the opening request.
  const savedFetch = w.fetch;
  w.fetch = async (u, opts) => String(u).includes('/api/v1/onboarding/state')
    ? {ok:true,status:200,json:async()=>({dismissed:true,completed:false,should_auto_show:false})}
    : savedFetch(u,opts);
  await w.openOnboardingOverlay(1, {automatic:true});
  const skipped = !w.document.body.classList.contains('has-ob-open');
  await w.openOnboardingOverlay(1);
  const manual = w.document.body.classList.contains('has-ob-open');
  w.closeOnboardingOverlay(false);

  console.log(JSON.stringify({
    errs, hasCopyBtn, hasCreateBtn, hasLocalizedFmKey, hasInlineCodeInFm,
    hasXssImg, hasCorruptAnchor, hasRenderedCode,
    skipped, manual, obBodyClassOpen, obBodyClassClosed, obHasBrandSvg,
    obStep1HasSkill, obStep3HasCopySkill, obStep4HasExtract,
  }));
  process.exit(0);
}, 120);
"""
    env = {**os.environ, "NODE_PATH": str(jsdom_dir)}
    proc = subprocess.run(["node", "-e", script, str(html_path)], capture_output=True, text=True, env=env, timeout=30.0)
    assert proc.returncode == 0, f"JSDOM failed:\n{proc.stdout}\n{proc.stderr}"
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["errs"] == []
    assert out["hasCopyBtn"] is True
    assert out["hasCreateBtn"] is True
    assert out["hasLocalizedFmKey"] is True
    assert out["hasInlineCodeInFm"] is True
    assert out["hasXssImg"] is False
    assert out["hasCorruptAnchor"] is False
    assert out["hasRenderedCode"] is True
    assert out["skipped"] and out["manual"]
    assert out["obBodyClassOpen"] is True
    assert out["obBodyClassClosed"] is True
    assert out["obHasBrandSvg"] is True
    assert out["obStep1HasSkill"] is True
    assert out["obStep3HasCopySkill"] is True
    assert out["obStep4HasExtract"] is True


def test_rec282_zero_input_onboarding_cold_start_return_bar_perms_and_clients_jsdom(tmp_path: Path) -> None:
    """REC-282: Zero manual text inputs across all 4 steps, 5-permission REC-266 sync, jump-out return bar,
    untruncated Step 3 clients, REC-265 one-click external memory import, zero-input extraction, and blank-machine Ready fallback.
    """
    repo_root = Path(__file__).resolve().parents[1]
    jsdom_dir = repo_root / "extensions" / "browser" / "node_modules"
    if not (jsdom_dir / "jsdom").is_dir():
        common = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=repo_root, text=True, capture_output=True, check=True, timeout=5,
        )
        jsdom_dir = Path(common.stdout.strip()).parent / "extensions" / "browser" / "node_modules"
    assert (jsdom_dir / "jsdom").is_dir(), "Install jsdom with npm ci in extensions/browser"

    ob_js = (repo_root / "packages" / "eval" / "src" / "context_eval" / "workbench_assets" / "onboarding.js").read_text(encoding="utf-8")
    wb_css = (repo_root / "packages" / "eval" / "src" / "context_eval" / "workbench_assets" / "workbench.css").read_text(encoding="utf-8")
    assert "body.native-macos .ob-return-bar {\n    padding-top: 22px;\n  }" in wb_css
    for forbidden in (
        "20 秒手动写",
        "立刻生成我的首批记忆",
        "ob_intro_role",
        "ob_intro_prefs",
        "ob_intro_projects",
        "ob_goal_input",
        "context-curator/SKILL.md",
        "云端轻量档",
        "Skill 护栏",
        ".slice(0, 4)",
    ):
        assert forbidden not in ob_js, f"Removed legacy onboarding artifact `{forbidden}` still present in onboarding.js"

    html = _render_workbench_html()
    html_path = tmp_path / "wb_rec282.html"
    html_path.write_text(html, encoding="utf-8")

    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const html = fs.readFileSync(process.argv[1], 'utf8');

async function runScenario(opts) {
  const errs = [];
  const importBodies = [];
  let discoveryCount = 0;
  const dreamBodies = [];
  let copiedTexts = [];

  const dom = new JSDOM(html, {
    url: 'http://127.0.0.1:8765/#today',
    runScripts: 'dangerously',
    pretendToBeVisual: true,
    beforeParse(win) {
      win.localStorage.setItem('rawmemory_quickstart_dismissed_v1', '1');
      win.addEventListener('error', (e) => errs.push(String(e.message || e)));
      win.addEventListener('unhandledrejection', (e) => errs.push(String(e.reason || e)));
      win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
      win.navigator.clipboard = { writeText: async (t) => { copiedTexts.push(String(t)); } };
      if (opts.nativePerms) {
        win.webkit = {
          messageHandlers: {
            nativeAction: {
              postMessage(msg) {
                setTimeout(() => {
                  win.__onNativeActionResult({
                    requestId: msg.requestId,
                    ok: true,
                    nativeHost: true,
                    permissions: opts.nativePerms,
                  });
                }, 2);
              },
            },
          },
        };
      }
      win.fetch = async (url, init) => {
        const u = String(url);
        if (u.includes('/api/v1/onboarding/state')) {
          return {
            ok: true, status: 200,
            json: async () => ({
              ok: true, completed: false, dismissed: false, current_step: 1, should_auto_show: false,
              summary: opts.summary,
            }),
          };
        }
        if (u.includes('/api/v1/connect/agent-memories/discover')) {
          discoveryCount++;
          if (opts.discoverError) {
            return { ok: false, status: 500, json: async () => ({ detail: opts.discoverError }) };
          }
          const payload = (importBodies.length > 0 && opts.discoverAfterImport) ? opts.discoverAfterImport : opts.discover;
          return { ok: true, status: 200, json: async () => payload };
        }
        if (u.includes('/api/v1/connect/agent-memories/import')) {
          importBodies.push(JSON.parse(String(init.body || '{}')));
          return {
            ok: true, status: 200,
            json: async () => ({
              ok: true,
              summary: opts.importSummary || { added: 2, skipped: 0, conflict: 0, failed: 0 },
              results: [],
            }),
          };
        }
        if (u.includes('/api/v1/dream/runners')) {
          return { ok: true, json: async () => ({
            active_runner: 'agy', runner_mode: 'auto', candidate_order: ['agy','codex'],
            runners: [{kind:'agy',label:'Antigravity CLI', ready:true}],
          }) };
        }
        if (u.includes('/api/v1/dream/run-now')) {
          dreamBodies.push(JSON.parse(String(init.body || '{}')));
          return { ok: true, status: 200, json: async () => ({ ok: true }) };
        }
        if (u.includes('/api/v1/dream/config')) {
          return { ok: true, status: 200, json: async () => ({ ok: true, running_now: false, latest_run: { status: 'succeeded', memories_added: 1, decisions_added: 0 } }) };
        }
        if (u.includes('/api/memory/atlas')) {
          return {
            ok: true, status: 200,
            json: async () => ({
              memories: [{ id: 'mem_1', kind: 'preference', title: '偏好简洁结论', body: '回复优先直给结论' }],
              decisions: [],
            }),
          };
        }
        if (u.includes('/api/agents/status')) {
          return {
            ok: true, status: 200,
            json: async () => ({
              connected_count: 1,
              installed_count: (opts.clients || []).filter((c) => c.installed).length,
              clients: opts.clients || [],
              tools: [],
            }),
          };
        }
        if (u.includes('/api/v1/telemetry/status')) {
          return { ok: true, status: 200, json: async () => ({ ok: true, decided: false, configured_enabled: false, env_disabled: false, preview_json: '{}' }) };
        }
        return { ok: true, status: 200, json: async () => ({}), text: async () => '{}' };
      };
    },
  });

  const tick = (ms = 40) => new Promise((r) => setTimeout(r, ms));
  await tick(90);
  const w = dom.window;
  const obEl = w.document.getElementById('onboardingOverlay');
  const retBar = w.document.getElementById('obReturnBar');

  await w.openOnboardingOverlay(1);
  await tick(40);

  const stepTextInputs = {};
  const stepJargonFound = {};
  const checkStepClean = (stepNum) => {
    const inputs = obEl.querySelectorAll('input:not([type="checkbox"]):not([type="radio"]):not([type="hidden"]), textarea');
    stepTextInputs[stepNum] = inputs.length;
    const txt = obEl.textContent || '';
    stepJargonFound[stepNum] = /20 秒手动写|立刻生成我的首批记忆|本轮提取目标|context-curator\/SKILL\.md|云端轻量档|Skill 护栏/.test(txt);
  };

  checkStepClean(1);

  // Step 2: 5 permissions + jump-out return bar
  w.setOnboardingStep(2);
  await tick(40);
  checkStepClean(2);
  const permPills = Array.from(obEl.querySelectorAll('.ob-perm-pill')).map((el) => el.textContent.trim());
  const permBarText = (obEl.querySelector('.ob-perm-bar') || {}).textContent || '';

  // Jump out from Step 2 -> verify return bar appears and restores Step 2
  obEl.querySelector('[data-ob-action="jump-tab"][data-tab="knowledge"]').click();
  await tick(30);
  const retAfterStep2Visible = !retBar.classList.contains('hidden');
  const retAfterStep2Text = retBar.textContent || '';
  retBar.querySelector('[data-ob-return-action="resume"]').click();
  await tick(40);
  const resumedStep2 = w.eval('ONBOARDING_STATE.open && ONBOARDING_STATE.step === 2');
  const retHiddenAfterResume = retBar.classList.contains('hidden');

  // Step 3: all detected clients displayed without slice(0, 4) + open-skills return bar
  w.setOnboardingStep(3);
  await tick(50);
  checkStepClean(3);
  const step3ClientCardsCount = obEl.querySelectorAll('.ob-ag-card').length;
  const toggleMoreBtn = obEl.querySelector('[data-ob-action="toggle-all-clients"]');
  let step3ExpandedCount = step3ClientCardsCount;
  if (toggleMoreBtn) {
    toggleMoreBtn.click();
    await tick(20);
    step3ExpandedCount = obEl.querySelectorAll('.ob-ag-card').length;
  }
  obEl.querySelector('[data-ob-action="open-skills"]').click();
  await tick(30);
  const retAfterStep3Visible = !retBar.classList.contains('hidden');
  const retAfterStep3Text = retBar.textContent || '';
  retBar.querySelector('[data-ob-return-action="resume"]').click();
  await tick(40);
  const resumedStep3 = w.eval('ONBOARDING_STATE.open && ONBOARDING_STATE.step === 3');

  // Step 4: zero-input cold start behavior
  w.setOnboardingStep(4);
  await tick(60);
  checkStepClean(4);
  if (discoveryCount !== 0) errs.push('File scan before explicit choice');
  obEl.querySelector('[data-testid="onboarding-import-choice"] button').click();
  await tick(60);
  if (discoveryCount !== 1) errs.push('Expected one user-requested file scan');
  const hasImportCard = Boolean(obEl.querySelector('[data-testid="onboarding-step4-import"]'));
  const hasExtractCard = Boolean(obEl.querySelector('[data-testid="onboarding-step4-extract"]'));
  const hasReadyCard = Boolean(obEl.querySelector('[data-testid="onboarding-step4-ready"]'));
  const hasDiscoverErrorCard = Boolean(obEl.querySelector('[data-testid="onboarding-step4-discover-error"]'));
  const discoverErrorText = (obEl.querySelector('[data-testid="onboarding-discover-error"]') || {}).textContent || '';
  const hasTestPromptBtn = Boolean(obEl.querySelector('[data-ob-action="copy-test-prompt"]'));

  let previewVisibleAfterImport = false;
  let importDoneText = '';
  let importRowTextAfter = '';
  let importBtnTextWhenRecheckingImported = '';
  if (opts.clickImport && hasImportCard) {
    if (!obEl.querySelector('[data-ob-action="import-agent-memories"]').disabled ||
        obEl.querySelector('input[data-ob-imp-source]:checked')) errs.push('Sources selected by default');
    const first = obEl.querySelector('input[data-ob-imp-source]');
    first.focus();
    first.click();
    await tick(20);
    if (w.document.activeElement?.dataset.obImpSource !== first.dataset.obImpSource) errs.push('Lost source focus');
    obEl.querySelector('[data-ob-action="import-agent-memories"]').click();
    await tick(90);
    previewVisibleAfterImport = Boolean(obEl.querySelector('[data-testid="onboarding-memory-preview"]'));
    importDoneText = (obEl.querySelector('.ob-imp-done-strip') || {}).textContent || '';
    if (obEl.querySelector('[data-testid="onboarding-step4-extract"]')?.textContent.includes('已导入其他 AI')) {
      errs.push('Import results leaked into extraction status');
    }
    importRowTextAfter = (obEl.querySelector('.ob-imp-row-sub') || {}).textContent || '';
    const cb = obEl.querySelector('input[data-ob-imp-source]');
    if (cb) {
      cb.checked = true;
      cb.dispatchEvent(new w.Event('change', { bubbles: true }));
      await tick(20);
      importBtnTextWhenRecheckingImported = (obEl.querySelector('[data-ob-action="import-agent-memories"]') || {}).textContent?.trim() || '';
    }
  }
  if (opts.clickExtract && hasExtractCard) {
    const beforeExtract = obEl.querySelector('[data-testid="onboarding-step4-extract"]').textContent;
    for (const word of ['Antigravity CLI','其他已配置的模型','云端模型','筛选片段']) {
      if (!beforeExtract.includes(word)) errs.push('Missing model disclosure: ' + word);
    }
    if (dreamBodies.length) errs.push('Runner inspection submitted a job without consent');
    obEl.querySelector('[data-ob-action="run-first-extract"]').click();
    await tick(50);
  }
  if (opts.clickCopyPrompt && hasTestPromptBtn) {
    const assert = require('node:assert/strict');
    const requests = [], tabs = [];
    w.fetch = async (url) => { requests.push(String(url)); return { ok: false }; };
    w.switchTab = tab => tabs.push(tab);
    const doc = w.document;
    const question = host => host.querySelector('.first-lookup-question').textContent;
    const status = host => host.querySelector('.first-lookup [role=status]').textContent;
    const copy = () => obEl.querySelector('[data-ob-action="copy-test-prompt"]');
    const lang = () => obEl.querySelector('[data-ob-action="lookup-language"]');
    const zh = question(obEl);
    assert.equal(obEl.querySelectorAll('.first-lookup').length, 1);
    assert.equal(copiedTexts.length, 0);
    copy().focus();
    copy().click();
    copy().click(); // Ignore duplicate activation while the clipboard promise is pending.
    await tick(0);
    assert.deepEqual(copiedTexts, [zh]);
    assert.match(status(obEl), /已复制.*确认后再发送/);
    assert.equal(doc.activeElement, copy());
    lang().click();
    assert.equal(doc.activeElement, lang());
    assert.equal(status(obEl), '');
    const en = question(obEl);
    copy().click();
    await tick(0);
    assert.deepEqual(copiedTexts, [zh, en]);
    assert.match(status(obEl), /Copied.*before sending/);
    lang().click();
    w.navigator.clipboard.writeText = async () => { throw Error('Denied'); };
    copy().click();
    await tick(0);
    assert.match(status(obEl), /未能自动复制/);
    assert.equal(w.getSelection().toString(), zh);
    const state = w.eval('STATE');
    state.agents.paused = true;
    copy().click();
    assert.match(status(obEl), /已暂停/);
    w.renderOnboardingOverlay();
    assert.equal(copy().disabled, true);
    state.agents.paused = false;
    obEl.querySelector('.first-lookup [data-tab=memory]').click();
    assert.deepEqual(tabs, ['memory']);
    assert.equal(w.eval('ONBOARDING_STATE.returnStep'), 4);

    // Reuse the actual Today event delegation. An unsuccessful install cannot show success
    // on behalf of a different, already connected client.
    const home = doc.getElementById('tab-today');
    w.localStorage.removeItem('rawmemory_quickstart_dismissed_v1');
    w._bindTodayActions(home);
    w.renderToday = () => { home.innerHTML = w.renderQuickStartCard(); };
    w.installAgentClient = async () => {};
    state.agents = { connected_count: 0, clients: [] };
    w.renderToday();
    assert.equal(home.querySelector('.qs-badge-req').textContent, '可选');
    assert.equal(home.querySelector('.first-lookup'), null);
    state.agents = { connected_count: 1, clients: [{ id: 'first', connected: true }] };
    await w.quickStartInstallAgent('second', 'Second');
    assert.equal(home.querySelector('.first-lookup'), null);
    w.installAgentClient = async id => state.agents.clients.push({id, connected: true});
    await w.quickStartInstallAgent('second', 'Second');
    assert.equal(question(home), zh);
    const todayCopy = home.querySelector('[data-tl-action="qs-copy-prompt"]');
    let finish;
    w.navigator.clipboard.writeText = t => new Promise(resolve => { finish = resolve; assert.equal(t, zh); });
    todayCopy.click();
    home.querySelector('[data-tl-action="lookup-language"]').click();
    finish();
    await tick(0);
    assert.equal(question(home), en);
    assert.equal(status(home), ''); // A late copy completion belongs to the previous language.
    home.querySelector('.first-lookup [data-home-action="open-all-memories"]').click();
    w.eval('CONNECT_HUB_STATE.tab = "remote"');
    home.querySelector('[data-home-action="chub-open-agents"]').click();
    assert.equal(w.eval('CONNECT_HUB_STATE.tab'), 'local');
    assert.deepEqual(tabs, ['memory', 'memory', 'agents']);
    state.agents.pause_recovery_required = true;
    assert.equal(w.renderQuickStartCard(), '');
    assert.deepEqual(requests, []);
  }
  w.closeOnboardingOverlay(false);
  dom.window.close();

  return {
    errs,
    stepTextInputs,
    stepJargonFound,
    permPills,
    permBarText,
    retAfterStep2Visible,
    retAfterStep2Text,
    resumedStep2,
    retHiddenAfterResume,
    step3ClientCardsCount,
    step3ExpandedCount,
    retAfterStep3Visible,
    retAfterStep3Text,
    resumedStep3,
    hasImportCard,
    hasExtractCard,
    hasReadyCard,
    hasDiscoverErrorCard,
    discoverErrorText,
    hasTestPromptBtn,
    importBodies,
    dreamBodies,
    previewVisibleAfterImport,
    importDoneText,
    importRowTextAfter,
    importBtnTextWhenRecheckingImported,
    copiedTexts,
  };
}

(async () => {
  const sixDetectedPlusOne = [
    { id: 'antigravity', name: 'Antigravity', installed: true, connected: true },
    { id: 'claude_code', name: 'Claude Code', installed: true, connected: false },
    { id: 'codex', name: 'Codex', installed: true, connected: false },
    { id: 'cursor', name: 'Cursor', installed: true, connected: false },
    { id: 'windsurf', name: 'Windsurf', installed: true, connected: false },
    { id: 'opencode', name: 'OpenCode', installed: true, connected: false },
    { id: 'zed', name: 'Zed', installed: false, connected: false },
  ];

  const importScenario = await runScenario({
    nativePerms: { calendar: true, reminders: false, accessibility: true, fullDiskAccess: false, screenRecording: false },
    clients: sixDetectedPlusOne,
    summary: { active_memories: 0, active_decisions: 0, total_events: 8, ai_chat_events: 8, connected_agents: 1, skills_count: 5 },
    discover: {
      ok: true,
      agents: [{ agent_id: 'claude_code', agent_name: 'Claude Code', source_count: 1, entry_count: 3, new_entry_count: 2 }],
      sources: [{ source_key: 'agsrc_1', agent_id: 'claude_code', agent_name: 'Claude Code', tier_label: '长期记忆', title: '个人偏好', display_path: '~/.claude/memory/prefs.md', entry_count: 3, new_entry_count: 2 }],
      totals: { agents_with_memories: 1, sources: 1, entries: 3, new_entries: 2 },
    },
    discoverAfterImport: {
      ok: true,
      agents: [{ agent_id: 'claude_code', agent_name: 'Claude Code', source_count: 1, entry_count: 3, new_entry_count: 0 }],
      sources: [{ source_key: 'agsrc_1', agent_id: 'claude_code', agent_name: 'Claude Code', tier_label: '长期记忆', title: '个人偏好', display_path: '~/.claude/memory/prefs.md', entry_count: 3, new_entry_count: 0 }],
      totals: { agents_with_memories: 1, sources: 1, entries: 3, new_entries: 0 },
    },
    importSummary: { added: 2, skipped: 0, conflict: 0, failed: 1 },
    clickImport: true,
  });

  const extractScenario = await runScenario({
    clients: sixDetectedPlusOne,
    summary: { active_memories: 0, active_decisions: 0, total_events: 12, ai_chat_events: 12, connected_agents: 1, skills_count: 5 },
    discover: { ok: true, agents: [], sources: [], totals: { sources: 0, entries: 0, new_entries: 0 } },
    clickExtract: true,
  });

  const blankScenario = await runScenario({
    clients: sixDetectedPlusOne,
    summary: { active_memories: 0, active_decisions: 0, total_events: 0, ai_chat_events: 0, connected_agents: 0, skills_count: 5 },
    discover: { ok: true, agents: [], sources: [], totals: { sources: 0, entries: 0, new_entries: 0 } },
    clickCopyPrompt: true,
  });

  const discoverErrorScenario = await runScenario({
    clients: sixDetectedPlusOne,
    summary: { active_memories: 0, active_decisions: 0, total_events: 0, ai_chat_events: 0, connected_agents: 0, skills_count: 5 },
    discoverError: '扫描超时，请重试',
  });

  console.log(JSON.stringify({ importScenario, extractScenario, blankScenario, discoverErrorScenario }));
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    env = {**os.environ, "NODE_PATH": str(jsdom_dir)}
    proc = subprocess.run(["node", "-e", script, str(html_path)], capture_output=True, text=True, env=env, timeout=30.0)
    assert proc.returncode == 0, f"REC-282 JSDOM failed:\n{proc.stdout}\n{proc.stderr}"
    out = json.loads(proc.stdout.strip().splitlines()[-1])

    for name in ("importScenario", "extractScenario", "blankScenario", "discoverErrorScenario"):
        sc = out[name]
        assert sc["errs"] == [], f"{name} runtime errors: {sc['errs']}"
        assert sc["stepTextInputs"] == {"1": 0, "2": 0, "3": 0, "4": 0}, f"{name} unexpectedly rendered text inputs: {sc['stepTextInputs']}"
        assert sc["stepJargonFound"] == {"1": False, "2": False, "3": False, "4": False}, f"{name} leaked jargon/legacy form"

    imp = out["importScenario"]
    # Step 2: all 5 REC-266 permission categories synced
    assert len(imp["permPills"]) == 5
    for perm_name in ("日历", "提醒事项", "辅助功能", "完全磁盘访问", "屏幕录制"):
        assert any(perm_name in p for p in imp["permPills"]), f"Missing Step 2 permission `{perm_name}`"
    assert "已开启 2 / 5" in imp["permBarText"]
    # Step 2 & 3 return bars work seamlessly
    assert imp["retAfterStep2Visible"] is True
    assert "返回新手引导（第 2 步）" in imp["retAfterStep2Text"]
    assert imp["resumedStep2"] is True
    assert imp["retHiddenAfterResume"] is True
    assert imp["retAfterStep3Visible"] is True
    assert "返回新手引导（第 3 步）" in imp["retAfterStep3Text"]
    assert imp["resumedStep3"] is True
    # Step 3 shows ALL 6 detected clients without slice(0, 4) truncation
    assert imp["step3ClientCardsCount"] == 6
    assert imp["step3ExpandedCount"] == 7
    # Step 4 Priority Path A (REC-265 one-click import) + secondary extract strip + failed count + live refreshed status
    assert imp["hasImportCard"] is True
    assert imp["hasExtractCard"] is True
    assert imp["hasReadyCard"] is False
    assert imp["importBodies"] == [{"authorized": True, "source_keys": ["agsrc_1"]}]
    assert imp["previewVisibleAfterImport"] is True
    assert "失败 1 条" in imp["importDoneText"]
    assert "已导入（共 3 条）" in imp["importRowTextAfter"]
    assert imp["importBtnTextWhenRecheckingImported"] == "重新核对所选来源（1 份）"

    # Step 4 Priority Path B (zero-input extraction from local history)
    ext = out["extractScenario"]
    assert ext["hasImportCard"] is False
    assert ext["hasExtractCard"] is True
    assert ext["hasReadyCard"] is False
    assert ext["dreamBodies"] == [{"force": True, "dry_run": False, "goal": None}]

    # Step 4 Blank New-Machine Fallback (no form! Ready status card + copyable test prompt)
    blk = out["blankScenario"]
    assert blk["hasImportCard"] is False
    assert blk["hasExtractCard"] is False
    assert blk["hasReadyCard"] is True
    assert blk["hasDiscoverErrorCard"] is False
    assert blk["hasTestPromptBtn"] is True
    zh, en = blk["copiedTexts"]
    assert all(x in zh for x in ("只读查询 Raw Memory", "核对原文", "日期、来源和一句原话", "数据源和同步状态", "无法连接", "不要写入"))
    assert all(x in en for x in ("read-only", "original", "date, source", "sync status", "cannot connect", "Do not write"))
    guide = (repo_root / "docs" / "AGENT_INSTALL.md").read_text(encoding="utf-8")
    assert zh in guide and en in guide
    assert "记住" not in zh and "remember" not in en.lower()
    assert "Remember that I prefer concise replies" not in guide

    # Step 4 Discovery Error surfaces retry card instead of falsely claiming machine is blank
    derr = out["discoverErrorScenario"]
    assert derr["hasReadyCard"] is False
    assert derr["hasDiscoverErrorCard"] is True
    assert "扫描超时，请重试" in derr["discoverErrorText"]

