"""Owner-facing cutover controls are opt-in, cancelable and resilient to stale previews."""

import subprocess
from pathlib import Path

from context_eval.workbench import _render_workbench_html


def test_markdown_upgrade_modal_is_explicit_cancelable_and_never_resubmits():
    root = Path(__file__).resolve().parents[1]
    script = r"""
const fs = require("node:fs"), assert = require("node:assert/strict");
const {JSDOM} = require("jsdom");
const calls=[], errors=[];
let mode="preview", serial=0, enabled=false;
const counts={
  source_rows:10, cards:7, left_in_place:3, user_profile:1, projects:1,
  global_memories:1, project_memories:1, global_decisions:0, project_decisions:1,
  pending_review_memories:1, pending_review_decisions:0, archived_decisions:1,
};
const token=()=>String(serial).padStart(32,"0");
const reply=(data,ok=true)=>({ok,status:ok?200:409,json:async()=>data,text:async()=>JSON.stringify(data)});
const dom = new JSDOM(fs.readFileSync(0,"utf8"),{
  url:"http://127.0.0.1:8765/#memory",runScripts:"dangerously",pretendToBeVisual:true,
  beforeParse(w){
    w.addEventListener("error",e=>errors.push(e.message));
    w.HTMLDialogElement.prototype.showModal=function(){this.setAttribute("open","")};
    w.HTMLDialogElement.prototype.close=function(){this.removeAttribute("open")};
    w.matchMedia=()=>({matches:false,addEventListener(){},removeEventListener(){}});
    w.fetch=async(url,options={})=>{
      const path=String(url);
      if(path.startsWith("/api/v2/md-memory/index")){
        if(enabled) return reply({enabled:true,memory_md:"# Index",groups:{user:[],projects:[],decisions:[],archive:[]},
          counts:{active:0,pending_review:0,archived:0}});
        return reply({enabled:false,migration_available:true});
      }
      if(path.startsWith("/api/memory/atlas"))return reply({
        summary:{active_memories:1,active_decisions:0},
        memories:[{id:"mem_demo",title:"note",body:"fixture",kind:"fact",scope:"global",status:"active",updated_at:Date.now()}],
        decisions:[],project_profiles:{}});
      if(path.startsWith("/api/v2/md-memory/migration/")){
        const action=path.split("/").at(-1), body=JSON.parse(options.body);
        calls.push([action,body]);
        if(action==="preview"){
          serial++;
          return reply({ok:true,preview_id:token(),counts:mode==="broken"?{...counts,cards:8}:counts});
        }
        if(action==="cancel")return reply({ok:true});
        if(mode==="conflict")return reply({detail:{code:"preview_changed",extra:"SENSITIVE"}},false);
        if(mode==="interrupted")throw new Error("SENSITIVE");
        await new Promise(resolve=>setTimeout(resolve,20));
        enabled=true;
        return reply({ok:true,enabled,counts});
      }
      return reply({});
    };
  },
});
const {document}=dom.window, wait=ms=>new Promise(resolve=>setTimeout(resolve,ms));
const opener=()=>document.querySelector("[data-ma-action=md-preview-migration]");
const dialog=()=>document.querySelector("#maMigration[open]");
const submit=()=>dialog().querySelector("[type=submit]");
const allow=()=>dialog().querySelector("[type=checkbox]");
const cancel=()=>dialog().querySelector("[data-cancel]");
const send=()=>dialog().querySelector("form").requestSubmit();
(async()=>{
  await wait(260);
  assert.ok(opener());
  assert.equal(calls.length,0);
  opener().click();
  await wait(5);
  assert.ok(dialog().textContent.includes("7 张") && dialog().textContent.includes("3 条"));
  assert.ok(submit().disabled && !allow().checked && document.activeElement===allow());
  send();
  assert.equal(calls.length,1);
  dialog().dispatchEvent(new dom.window.Event("cancel",{cancelable:true}));
  assert.equal(dialog(),null);
  assert.equal(document.activeElement,opener());
  assert.deepEqual(calls.at(-1),["cancel",{preview_id:token()}]);
  opener().click();
  await wait(5);
  const nativeClosed=dialog();
  nativeClosed.close();
  nativeClosed.dispatchEvent(new dom.window.Event("close"));
  assert.equal(document.getElementById("maMigration"),null);
  assert.deepEqual(calls.at(-1),["cancel",{preview_id:token()}]);
  mode="broken";
  opener().click();
  await wait(5);
  assert.ok(submit().textContent.includes("重新预览"));
  assert.equal(calls.filter(c=>c[0]==="confirm").length,0);
  mode="conflict";
  submit().click();
  await wait(5);
  allow().click();
  submit().click();
  await wait(5);
  assert.deepEqual(calls.at(-1),["confirm",{preview_id:token(),confirm:true,allow_empty:false}]);
  assert.ok(dialog().textContent.includes("已变化") && !dialog().textContent.includes("SENSITIVE"));
  mode="interrupted";
  submit().click();
  await wait(5);
  assert.ok(!allow().checked && submit().disabled);
  allow().click();
  submit().click();
  await wait(5);
  assert.ok(!dialog().textContent.includes("SENSITIVE"));
  assert.equal(submit().textContent,"重新加载");
  submit().click();
  await wait(60);
  assert.equal(calls.filter(c=>c[0]==="confirm").length,2);
  assert.ok(opener());
  mode="success";
  opener().click();
  await wait(5);
  allow().click();
  submit().click();
  send();
  dialog().dispatchEvent(new dom.window.Event("cancel",{cancelable:true}));
  assert.ok(dialog() && cancel().disabled && submit().disabled);
  await wait(70);
  assert.equal(calls.filter(c=>c[0]==="confirm").length,3);
  assert.equal(submit().textContent,"查看记忆");
  submit().click();
  assert.ok(document.querySelector(".mdm-only-shell") && !opener() && !dialog());
  assert.deepEqual(errors,[]);
  dom.window.close();
})().catch(e=>{console.error(e);dom.window.close();process.exitCode=1;});
"""
    subprocess.run(
        ["node", "-e", script], input=_render_workbench_html(), text=True,
        cwd=root / "extensions/browser", check=True, timeout=30,
    )
