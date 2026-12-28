"""Real Workbench form controls with a simulated, revision-checked desktop schedule."""

import subprocess
from pathlib import Path

from context_eval.workbench import _render_workbench_html


def test_desktop_schedule_requires_separate_user_intent(tmp_path):
    root = Path(__file__).resolve().parents[1]
    browser = root / "extensions/browser"
    if not (browser / "node_modules/jsdom").is_dir():
        common = subprocess.check_output(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=root,
            text=True,
            timeout=5,
        )
        browser = Path(common.strip()).parent / "extensions/browser"
    html = tmp_path / "workbench.html"
    html.write_text(_render_workbench_html(), encoding="utf-8")
    script = r"""
const fs = require("node:fs"), assert = require("node:assert/strict"), {JSDOM} = require("jsdom");
let state = "off", time = "23:30", revision = 1, offline = false;
const posts = [], errors = [];
function status() {
  const [schedule_hour, schedule_minute] = time.split(":").map(Number);
  const enabled = state === "configured";
  return {
    config: {enabled, runner_mode:"auto", auto_triage_noise:true, schedule_hour, schedule_minute},
    scheduler: {app_schedule: state, schedule_revision: String(revision).padStart(64,"0"), schedule_label:time, enabled},
    runners: {active_runner:"codex",recommended_runner:"codex", has_automated_runner:true, runners:[]}
  };
}
async function mockFetch(url, options = {}) {
  const reply = (obj, code=200) => ({ok:code===200, status:code, json:async()=>obj, text:async()=>JSON.stringify(obj)});
  if (String(url)!=="/api/v1/dream/config") return reply({});
  if (offline) return reply({detail:"offline"},503);
  if (options.method==="POST") {
    const body=JSON.parse(options.body);
    posts.push(body);
    if (state && body.schedule_revision!==status().scheduler.schedule_revision) return reply({detail:"状态已经变化"},409);
    if (body.schedule_action) {
      state = body.enabled ? "configured" : "off";
      time = [body.schedule_hour, body.schedule_minute].map(n=>String(n).padStart(2,"0")).join(":");
    }
    revision++;
  }
  return reply(status());
}
const dom = new JSDOM(fs.readFileSync(process.argv[1],"utf8"),{
  runScripts:"dangerously",url:"http://127.0.0.1:8765/#today",pretendToBeVisual:true,
  beforeParse(w) {
    w.fetch=mockFetch;
    w.matchMedia=()=>({matches:false,addEventListener(){},removeEventListener(){}});
    w.localStorage.setItem("rawmemory_quickstart_dismissed_v1","1");
    w.addEventListener("error",e=>errors.push(String(e.message)));
  }
});
const w=dom.window, el=(s)=>w.document.querySelector(s), wait=(ms)=>new Promise(r=>setTimeout(r,ms));
async function test() {
  await wait(40);
  const ctrl = w.eval("DREAM_CTRL_STATE");
  function draw() {
    ctrl.data=status();
    w.renderDreamStatusSlot();
  }
  async function save() {
    const count=posts.length;
    el('[data-dc-action="save-settings"]').click();
    for (let i=0; i<100 && ctrl.saving; i++) await wait(5);
    assert.equal(ctrl.saving,false);
    assert.equal(posts.length,count+1);
    return posts.at(-1);
  }
  // The settings list and the shortcut must lead to the very same editor.
  w.openSettingsModal();
  el('[data-settings-action="open-organize"]').click();
  assert.equal(w.location.hash,"#organize");
  assert.ok(el("#settingsModal").classList.contains("hidden"));
  assert.ok(!el("#tab-today #dc_time"));
  assert.equal(w.document.querySelectorAll("#dc_time").length,1);
  assert.equal(posts.length,0);
  el("#dc_extraction_goal").value="draft";
  el("#dc_extraction_goal").dispatchEvent(new w.Event("input",{bubbles:true}));
  el("#dream-back").click();
  assert.ok(!el("#settingsModal").classList.contains("hidden"));
  w.closeSettingsModal();
  el(".hb-sched-pill").click();
  w.renderDreamStatusSlot();
  assert.equal(el("#dc_extraction_goal").value,"draft");
  offline=true;
  await w.loadDreamControlStatus(true);
  assert.ok(el('[data-dc-action="retry-config"]'));
  assert.ok(!el("#dc_time"));
  assert.doesNotMatch(el(".hb-sched-pill").textContent,/23:30/);
  offline=false;
  el('[data-dc-action="retry-config"]').click();
  for (let i=0; i<100 && ctrl.loading; i++) await wait(5);
  assert.equal(el("#dc_extraction_goal").value,"draft");
  el('[data-dc-action="discard-settings"]').click();
  assert.equal(el("#dc_extraction_goal").value,"");
  assert.equal(posts.length,0);
  draw();
  assert.equal(el("#dc_enabled").getAttribute("aria-checked"),"false");
  assert.ok(el("#dc_time").disabled);
  assert.match(el("#hb-header-sched-host").textContent,/未开启/);
  assert.match(el("#dream-status-host").textContent,/退出应用后/);
  el("#dc_extraction_goal").value="Retain customer decisions";
  let p=await save();
  assert.equal(p.extraction_goal,"Retain customer decisions");
  for (const k of ["enabled","schedule_action","schedule_hour","schedule_minute"]) assert.ok(!(k in p),k);
  assert.equal(state,"off");
  el("#dc_enabled").click();
  assert.ok(!el("#dc_time").disabled);
  el("#dc_time").value="00:00";
  p=await save();
  assert.equal(p.schedule_action,"enable");
  assert.ok(p.enabled && state==="configured");
  assert.deepEqual([p.schedule_hour,p.schedule_minute],[0,0]);
  assert.equal(el("#dc_time").value,"00:00");
  p=await save();
  assert.ok(!("enabled" in p) && !("schedule_action" in p));
  el("#dc_time").value="05:30";
  el("#dc_time").dispatchEvent(new w.Event("change",{bubbles:true}));
  w.renderDreamStatusSlot();
  assert.equal(el("#dc_time").value,"05:30");
  p=await save();
  assert.equal(p.schedule_action,"reschedule");
  assert.equal(time,"05:30");
  el("#dc_enabled").click();
  const previous=revision++;
  time="06:00"; // Another window saved its own change first.
  await w.loadDreamControlStatus(true); // A poll must not rebase our draft onto its revision.
  assert.equal(el("#dc_enabled").getAttribute("aria-checked"),"false");
  p=await save();
  assert.equal(Number(p.schedule_revision),previous);
  assert.equal(state,"configured");
  assert.equal(el("#dc_time").value,"06:00");
  assert.equal(el("#dc_enabled").getAttribute("aria-checked"),"true");
  el("#dc_enabled").click();
  p=await save();
  assert.equal(p.schedule_action,"pause");
  assert.ok(!p.enabled && state==="off");
  for (state of ["conflict","unavailable"]) {
    draw();
    assert.ok(el("#dc_enabled").disabled && el("#dc_time").disabled);
    assert.match(el("#hb-header-sched-host").textContent,/待确认/);
    assert.doesNotMatch(el(".dc-sched-note").textContent,/已生效|已暂停/);
    assert.ok(!el('[data-dc-action="run-now"]').disabled);
    assert.ok(!("schedule_action" in await save()));
  }
  state=null;
  draw();
  p=await save();
  assert.ok("enabled" in p && "schedule_hour" in p && !("schedule_revision" in p));
  assert.deepEqual(errors,[]);
}
test().catch(err=>{console.error(err);process.exitCode=1}).finally(()=>w.close());
"""
    proc = subprocess.run(
        ["node", "-e", script, str(html)],
        cwd=browser,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr[-1600:]
