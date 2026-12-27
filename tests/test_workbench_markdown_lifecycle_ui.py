"""Exercise actual Today event handlers and active Markdown focus without live endpoints."""

import subprocess
from pathlib import Path

from context_eval.workbench import _render_workbench_html


def test_maintenance_links_recheck_live_files_and_never_post_legacy_mutations():
    root = Path(__file__).resolve().parents[1]
    script = r"""
const fs = require("node:fs"), assert = require("node:assert/strict");
const {JSDOM} = require("jsdom");
const errors=[], calls=[], toast=[], focused=[];
const first={id:"mem_demo",kind:"workflow",title:'Trial <>"',rel_path:'user/notes.md',
  status:"active",agent_visible:true,sha256:"a".repeat(64)};
const second={...first,id:"dec_other",kind:"decision",rel_path:"decisions/second.md",sha256:"b".repeat(64)};
const snapshot={storage:"markdown",counts:{expiring_soon:1,procedural_candidates:1,procedural_active:1},
  expiring_soon:[first],procedural_candidates:[first],procedural_active:[first],
  conflict_candidates:[{item_a:{...first,snippet:"First <iframe>"},item_b:{...second,snippet:"Second content"},reason:"Mismatch"}]};
let visible=[first,second], offline=false;
const reply=data=>({ok:true,status:200,json:async()=>data,text:async()=>JSON.stringify(data)});
const dom = new JSDOM(fs.readFileSync(0,"utf8"),{
  url:"http://127.0.0.1:8765/#today",runScripts:"dangerously",pretendToBeVisual:true,
  beforeParse(w){
    w.addEventListener("error",e=>errors.push(e.message));
    w.matchMedia=()=>({matches:false,addEventListener(){},removeEventListener(){}});
    w.fetch=async(url,options={})=>{
      const path=String(url);
      calls.push([path,options.method || "GET"]);
      if(path.startsWith("/api/v2/md-memory/index")){
        if(offline)throw new Error("PRIVATE");
        return reply({enabled:true,groups:{user:visible,projects:[],decisions:[],archive:[]}});
      }
      if(path==="/api/v1/dream/lifecycle"){
        if(offline)throw new Error("PRIVATE");
        return reply(snapshot);
      }
      return reply({ok:true,items:[],total:0});
    };
  },
});
const w=dom.window, host=w.document.createElement("div"), wait=ms=>new Promise(resolve=>setTimeout(resolve,ms));
const render=()=>{host.innerHTML=w.renderDreamLifecycleSectionHtml()};
const open=()=>host.querySelector("[data-dc-action=lc-open-file]");
(async()=>{
  await wait(60);
  w.showToast=msg=>toast.push(msg);
  w.navigateToMemoryItem=(id,kind)=>focused.push([id,kind]);
  w.bindDreamStatusEvents(host);
  w.eval("DREAM_CTRL_STATE.showLifecycle=true;");
  await w.loadDreamLifecycle(true);
  render();
  assert.equal(host.querySelectorAll("[data-dc-action=lc-open-file]").length,5);
  assert.equal(host.querySelectorAll("[data-dc-action=lc-promote],[data-dc-action=lc-demote],[data-dc-action=lc-extend]").length,0);
  assert.ok(!host.textContent.includes("自动带给"));
  assert.ok(host.textContent.includes("First <iframe>") && host.textContent.includes("Second content"));
  assert.equal(host.querySelector("iframe"),null);
  calls.length=0;
  open().click();await wait(10);
  assert.deepEqual(focused,[[first.id,"memory"]]);
  [...host.querySelectorAll("button")].find(b=>b.textContent==="第二条").click();
  await wait(10);
  assert.deepEqual(focused.at(-1),[second.id,"decision"]);
  for(const changed of [
    {...first,rel_path:"user/moved.md"}, {...first,status:"archived"}, {...first,agent_visible:false},
    {...first,sha256:"c".repeat(64)}, null,
  ]){
    visible=changed?[changed]:[];
    render();open().click();await wait(10);
    assert.match(toast.at(-1),/重新核对/);
    assert.equal(focused.length,2);
  }
  visible=[first,second];
  offline=true;
  render();open().click();await wait(10);
  assert.match(toast.at(-1),/重试/);
  assert.equal(focused.length,2);
  await w.loadDreamLifecycle(true);render();
  assert.ok(host.textContent.includes("重新加载维护建议") && !host.textContent.includes("PRIVATE"));
  offline=false;
  host.querySelector("[data-dc-action=lc-retry]").click();
  await wait(10);render();assert.ok(open());
  assert.ok(calls.filter(([url])=>url.includes("lifecycle")||url.includes("md-memory")).every(([,method])=>method==="GET"));
  w.eval("DREAM_CTRL_STATE.lifecycle={counts:{expiring_soon:1},expiring_soon:[{id:'m1',title:'legacy'}]}");
  render();
  assert.ok(!host.textContent.includes("legacy") && !host.querySelector("[data-dc-action=lc-extend]"));
  w.eval("STATE.maMdOnly=false");
  render();
  assert.ok(!open() && host.querySelector("[data-dc-action=lc-extend]"));
  assert.deepEqual(errors,[]);
  w.close();
})().catch(e=>{console.error(e);dom.window.close();process.exitCode=1;});
"""
    subprocess.run(
        ["node", "-e", script], input=_render_workbench_html(), text=True,
        cwd=root / "extensions/browser", check=True, timeout=30,
    )
