"""Drive the actual owner controls in an isolated page with synthetic old notes."""

import subprocess
from pathlib import Path

from context_eval.workbench import _render_workbench_html


def test_old_notes_never_preview_automatically_or_write_without_individual_consent():
    root = Path(__file__).resolve().parents[1]
    script = r"""
const fs = require("node:fs"), assert = require("node:assert/strict");
const {JSDOM} = require("jsdom");
const calls=[], errors=[], wait=ms=>new Promise(resolve=>setTimeout(resolve,ms));
const reply=(data,ok=true)=>({ok,status:ok?200:409,json:async()=>data,text:async()=>JSON.stringify(data)});
let serial=0, conflict=true;
const dom = new JSDOM(fs.readFileSync(0,"utf8"),{
  url:"http://127.0.0.1:8765/#memory",runScripts:"dangerously",pretendToBeVisual:true,
  beforeParse(w){
    w.addEventListener("error",e=>errors.push(e.message));
    w.HTMLDialogElement.prototype.showModal=function(){this.setAttribute("open","")};
    w.HTMLDialogElement.prototype.close=function(){this.removeAttribute("open")};
    w.matchMedia=()=>({matches:false,addEventListener(){},removeEventListener(){}});
    w.fetch=async(url,options={})=>{
      const path=String(url);
      if(path.startsWith("/api/v2/md-memory/index")) return reply({
        enabled:true,legacy_notes_available:true,memory_md:"# Index",
        groups:{user:[],projects:[],decisions:[],archive:[]},counts:{active:0,pending_review:0,archived:0},
      });
      if(!path.includes("/legacy-notes/")) return reply({});
      calls.push([path,JSON.parse(options.body)]);
      assert.equal(options.method,"POST");
      if(path.includes("/preview")){
        serial++;
        return reply({items:["A","B"].map(letter=>({
          kind:"preference",title:letter+"<iframe>",body:"<img src=x>",tags:["example"],
          created_at:1234567890,preview_id:letter+String(serial).padStart(31,"0"),
        }))});
      }
      await wait(20);
      return conflict ? reply({detail:"HIDDEN_SERVER_INFO"},false) : reply({ok:true,saved:true});
    };
  },
});
const doc=dom.window.document;
const open=()=>doc.querySelector("[data-ma-action=md-review-legacy]").click();
const one=q=>doc.querySelector("#maLegacyNotes "+q);
const submit=()=>one("[type=submit]");
const dialog=()=>doc.getElementById("maLegacyNotes");
(async()=>{
  await wait(280);
  assert.deepEqual(calls,[]);
  open(); await wait(10);
  assert.ok(submit().disabled && !one("input:checked") && !one("img, #maLegacyNotes iframe"));
  assert.equal(one("h3").textContent, "A<iframe>");
  assert.equal(one("[data-body]").textContent,"<img src=x>");
  one("input[value=save]").click();
  one("[data-next]").click();
  assert.equal(one("h3").textContent, "B<iframe>");
  assert.ok(submit().disabled && !one("input:checked"));
  dialog().dispatchEvent(new dom.window.Event("cancel",{cancelable:true}));
  assert.ok(!dialog() && calls.length===1);
  open(); await wait(10);
  one("input[value=dismiss]").click();
  submit().click(); one("form").requestSubmit();
  dialog().dispatchEvent(new dom.window.Event("cancel",{cancelable:true}));
  assert.ok(dialog() && submit().disabled);
  await wait(40);
  assert.ok(!dialog().textContent.includes("HIDDEN_SERVER_INFO") && !dialog().textContent.includes("<img"));
  assert.equal(calls.length,3);
  assert.deepEqual(calls.at(-1)[1],{preview_id:"A"+String(2).padStart(31,"0"),action:"dismiss",confirm:true});
  conflict=false;
  submit().click(); await wait(10);
  assert.ok(submit().disabled && !one("input:checked"));
  one("[data-next]").click(); one("input[value=save]").click(); submit().click(); await wait(45);
  assert.deepEqual(calls.at(-1)[1],{preview_id:"B"+String(3).padStart(31,"0"),action:"save",confirm:true});
  assert.ok(dialog().textContent.includes("Markdown"));
  one("[data-close]").click(); await wait(30);
  assert.ok(!dialog() && calls.length===5);
  // Repeated Escape can cause a native close even after preventDefault().
  open(); await wait(10);
  one("input[value=save]").click(); submit().click();
  dialog().close();
  dialog().dispatchEvent(new dom.window.Event("close"));
  await wait(60);
  assert.ok(!dialog() && calls.length===7);
  open(); await wait(10);
  assert.ok(submit().disabled && !one("input:checked"));
  one("[data-close]").click();
  assert.deepEqual(errors,[]);
  dom.window.close();
})().catch(e=>{console.error(e);dom.window.close();process.exitCode=1;});
"""
    subprocess.run(
        ["node", "-e", script], input=_render_workbench_html(), text=True,
        cwd=root / "extensions/browser", check=True, timeout=30,
    )
