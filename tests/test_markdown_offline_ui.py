"""Exercise the real Memory tab across directory loss, reconnection, and competing writes."""

import subprocess
from pathlib import Path

from context_eval.workbench import _render_workbench_html


def test_offline_markdown_never_reopens_legacy_atlas_or_rebases_a_draft():
    browser = Path(__file__).resolve().parents[1] / "extensions/browser"
    script = r"""
const fs = require("node:fs"), assert = require("node:assert/strict"), {JSDOM} = require("jsdom");
const root = '/Users/Fixture & <b>Example</b>/memory';
const card = {id:"mem_one",kind:"preference",title:"OLD TITLE",body:"OLD TEXT",status:"active",
  rel_path:"user/example.md",sha256:"a".repeat(64),tags:[],evidence_ids:[],agent_visible:true};
const groups = {user:[],projects:[],decisions:[],archive:[]};
const offline = {root,enabled:true,unavailable:true,reason:"memory_unavailable",migration_available:false,
  memory_md:"",groups,counts:{active:0,pending_review:0,projects:0,archived:0}};
const online = {root,enabled:true,memory_md:"# INDEX",groups:{...groups,user:[card]},
  counts:{active:1,pending_review:0,projects:0,archived:0}};
const missing = {detail:"记忆目录暂不可用。请恢复原来的 memory 文件夹及其中的索引文件，再重试。"};
const calls=[], writes=[], copied=[], errors=[], probes=[];
const reply=(data,status=200)=>({ok:status<400,status,json:async()=>data,text:async()=>JSON.stringify(data)});
let index=offline, file=card, allowDiscard=false, denyClipboard=false, offlineWrite=true;
let fetchDelay, staleRequest, releaseStale;
const dom=new JSDOM(fs.readFileSync(0,"utf8"),{
  url:"http://127.0.0.1:8765/#memory",runScripts:"dangerously",pretendToBeVisual:true,
  beforeParse(w){
    w.matchMedia=()=>({matches:false,addEventListener(){},removeEventListener(){}});
    w.addEventListener("error",e=>errors.push(e.message));
    w.confirm=()=>allowDiscard;
    Object.defineProperty(w.navigator,"clipboard",{value:{
      writeText:async text=>{if(denyClipboard)throw Error();copied.push(text);},
    }});
    w.fetch=async(url,options={})=>{
      const path=String(url).split("?")[0], method=options.method||"GET";
      calls.push(path);
      if(path.endsWith("/md-memory/index") || path.endsWith("/md-memory/status")){
        if(fetchDelay)await fetchDelay;
        if(!index)throw Error("disconnected");
        if(path.endsWith("/status")){
          probes.push(String(url));
          return reply({enabled:index.enabled,root:index.root,unavailable:!!index.unavailable,reason:index.reason});
        }
        return reply(index);
      }
      if(path.endsWith("/md-memory/card") && method==="GET"){
        if(staleRequest)return staleRequest;
        if(index.unavailable)return reply(missing,409);
        return file?reply({card:file,evidence:[]}):reply({},404);
      }
      if(path.includes("/md-memory/") && method!=="GET"){
        writes.push([method,JSON.parse(options.body)]);
        return reply(offlineWrite?missing:{detail:"文件已更新，请重新读取。"},409);
      }
      return reply({items:[],total:0});
    };
  },
});
const w=dom.window, d=w.document, tab=d.querySelector("#tab-memory");
const action=name=>tab.querySelector('[data-ma-action="md-'+name+'"]');
const field=id=>d.getElementById("ma_md_"+id);
const tick=ms=>new Promise(resolve=>setTimeout(resolve,ms||10));
const retry=async value=>{index=value; action("retry-library").click();await tick();};
const suspended=()=>{
  assert.ok(tab.querySelector(".mdm-offline"));
  assert.ok(!tab.querySelector(".mdm-item,.mdm-stage,input,textarea:not([readonly])"));
  assert.ok(!action("preview-migration")&&!action("open-create")&&!action("start-edit"));
  assert.doesNotMatch(tab.textContent,/OLD TITLE|OLD TEXT|# INDEX|草稿正文|秘密项目/);
  assert.ok(w.eval("STATE.maMdOnly && !STATE.maMigrationAvailable && !STATE.maMdCardDetail && !STATE.maMdIndex"));
};
(async()=>{
  await tick(250);
  suspended();
  const path=tab.querySelector("code");
  assert.equal(path.textContent,root);
  assert.equal(path.childElementCount,0);
  action("copy-location").click();
  assert.equal(copied.pop(),root);
  await retry(offline);
  assert.match(tab.querySelector(".mdm-offline-response").textContent,/仍无法读取/);
  await retry({enabled:false,migration_available:true});
  await retry({...online,root:"/other/memory"});
  suspended();
  let finish;
  fetchDelay=new Promise(resolve=>{finish=resolve});
  index=online;
  action("retry-library").click();
  assert.ok(action("retry-library").disabled);
  finish();fetchDelay=null;
  await tick();
  assert.ok(action("open-create"));
  tab.querySelector('[data-path="user/example.md"][data-ma-action="md-select-file"]').click();
  await tick();
  action("start-edit").click();
  const dirty="草稿正文\n**新的段落**";
  field("ed_title").value="标题 <b>";
  field("ed_body").value=dirty;
  const previous=probes.length;
  w.dispatchEvent(new w.Event("focus"));
  w.dispatchEvent(new w.Event("focus"));
  await tick();
  assert.deepEqual(probes.slice(previous),["/api/v2/md-memory/status?health_only=true"]);
  assert.equal(field("ed_body").value,dirty);
  assert.ok(w.eval("STATE.maMdCardDetail.card.id==='mem_one' && STATE.maMdIndex.groups.user.length===1"));
  action("save-edit").click();
  await tick();
  suspended();
  assert.ok(w._maMdDirty());
  assert.ok(!w.dispatchEvent(new w.Event("beforeunload",{cancelable:true})));
  assert.equal(writes.length,1);
  assert.equal(writes[0][1].expected_sha256,card.sha256);
  action("backup-draft").click();
  assert.equal(copied.pop(),"标题 <b>\n\n"+dirty);
  denyClipboard=true;
  action("backup-draft").click();
  await tick();
  const fallback=d.getElementById("maMdOfflineCopy");
  assert.ok(!fallback.hidden && fallback.readOnly && fallback.value.endsWith(dirty));
  assert.equal(fallback.selectionEnd,fallback.value.length);
  denyClipboard=false;
  await w.loadMemoryLibrary({silent:true,reprobeMd:true});
  suspended();
  await retry(online);
  assert.equal(field("ed_title").value,"标题 <b>");
  assert.equal(field("ed_body").value,dirty);
  assert.equal(writes.length,1);
  // A background scan discovering a move must not discard the interrupted form.
  index={...online,groups};
  await w.loadMemoryLibrary({silent:true});
  suspended();
  assert.ok(action("discard-held"));
  await retry(online);
  assert.equal(field("ed_body").value,dirty);
  offlineWrite=false;
  action("save-edit").click();
  await tick();
  assert.equal(writes[1][1].expected_sha256,card.sha256);
  assert.ok(tab.querySelector(".mdm-conflict")&&!action("retry-library"));
  index=offline;
  w.dispatchEvent(new w.Event("focus"));
  await tick();
  suspended();
  assert.equal(probes.at(-1),"/api/v2/md-memory/status?health_only=true");
  for(const diff of [{id:"new"},{rel_path:"other.md"},{sha256:"b".repeat(64)},
                     {expired:true},{evidence_withheld:true}]){
    await retry({...online,groups:{...groups,user:[{...card,...diff}]}});
    suspended();
    assert.ok(action("discard-held"));
  }
  // A write between the two GETs must not turn a draft into a write against the new revision.
  for(file of [null,{...card,sha256:"c".repeat(64)}]){
    await retry(online);
    suspended();
    assert.ok(action("discard-held"));
  }
  action("discard-held").click();
  assert.ok(w._maMdDirty()&&action("discard-held"));
  allowDiscard=true;
  action("discard-held").click();
  await tick();
  assert.ok(!w._maMdDirty()&&action("open-create"));
  assert.equal(writes.length,2);

  action("open-create").click();
  const values={title:"新卡片",kind:"fact",proj:"秘密项目",body:dirty};
  for(const [key,value] of Object.entries(values))field("new_"+key).value=value;
  index=null;
  await w.loadMemoryLibrary({silent:true});
  suspended();
  assert.match(tab.textContent,/暂时无法连接工作台/);
  await retry(online);
  for(const [key,value] of Object.entries(values))assert.equal(field("new_"+key).value,value);
  index=offline;
  await w.loadMemoryLibrary({silent:true});
  suspended();
  await retry(online);
  assert.equal(field("new_body").value,dirty);
  action("cancel-create").click();
  staleRequest=new Promise(resolve=>{releaseStale=resolve});
  tab.querySelector('[data-path="user/example.md"][data-ma-action="md-select-file"]').click();
  await tick();
  index=offline;
  await w.loadMemoryLibrary({silent:true});
  suspended();
  await retry({...online,groups,counts:offline.counts});
  releaseStale(reply({card,evidence:[]}));
  await tick();
  assert.doesNotMatch(tab.textContent,/OLD TITLE|OLD TEXT/);
  assert.ok(w.eval("!STATE.maMdCardDetail"));
  assert.equal(writes.length,2);
  assert.ok(!calls.some(path=>path.startsWith("/api/memory/atlas")||path.includes("/migration/")));
  assert.deepEqual(errors,[]);
  w.close();
})().catch(e=>{console.error(e);w.close();process.exitCode=1});
"""
    subprocess.run(
        ["node", "-e", script], input=_render_workbench_html(), text=True,
        cwd=browser, check=True, timeout=30,
    )


def test_failed_initial_probe_waits_for_explicit_legacy_response():
    browser = Path(__file__).resolve().parents[1] / "extensions/browser"
    script = r"""
const fs = require("node:fs"), assert = require("node:assert/strict"), {JSDOM} = require("jsdom");
let ready=false, atlas=0, migrated=false, previews=0;
const dom=new JSDOM(fs.readFileSync(0,"utf8"),{
  url:"http://127.0.0.1:8765/#memory",runScripts:"dangerously",pretendToBeVisual:true,
  beforeParse(w){
    w.matchMedia=()=>({matches:false,addEventListener(){},removeEventListener(){}});
    w.HTMLDialogElement.prototype.showModal=function(){this.setAttribute("open","")};
    w.HTMLDialogElement.prototype.close=function(){this.removeAttribute("open")};
    w.fetch=async url=>{
      const path=String(url);
      if(path.startsWith("/api/v2/md-memory/index")){
        if(!ready)throw Error("disconnected");
        if(migrated)return {ok:true,json:async()=>({
          enabled:true,unavailable:true,reason:"memory_unavailable",root:"/fixture/memory",
        })};
        return {ok:true,json:async()=>({enabled:false,migration_available:true})};
      }
      if(path.endsWith("/migration/preview")){
        previews++;
        return {ok:false,status:409,json:async()=>({detail:{code:"memory_unavailable"}})};
      }
      if(path.startsWith("/api/memory/atlas"))atlas++;
      return {ok:true,json:async()=>({summary:{},memories:[],decisions:[],project_profiles:{}})};
    };
  },
});
const w=dom.window, tab=w.document.querySelector("#tab-memory");
const wait=ms=>new Promise(resolve=>setTimeout(resolve,ms));
(async()=>{
  await wait(220);
  assert.equal(atlas,0);
  assert.match(tab.textContent,/暂时无法连接工作台/);
  assert.ok(!tab.querySelector("[data-ma-action=md-preview-migration]"));
  ready=true;
  tab.querySelector("[data-ma-action=md-retry-library]").click();
  await wait(70);
  assert.ok(atlas>0);
  assert.ok(tab.querySelector("[data-ma-action=md-preview-migration]"));
  const previous=atlas;
  migrated=true;
  tab.querySelector("[data-ma-action=md-preview-migration]").click();
  await wait(50);
  assert.equal(previews,1);
  assert.equal(atlas,previous);
  assert.ok(!w.document.querySelector("#maMigration,[data-ma-action=md-preview-migration]"));
  assert.equal(tab.querySelector(".mdm-offline-path code").textContent,"/fixture/memory");
  w.close();
})().catch(e=>{console.error(e);w.close();process.exitCode=1});
"""
    subprocess.run(
        ["node", "-e", script], input=_render_workbench_html(), text=True,
        cwd=browser, check=True, timeout=30,
    )
