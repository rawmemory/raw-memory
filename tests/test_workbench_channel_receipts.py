"""Browser-side assertions for late responses and partial syncs."""

import subprocess
from pathlib import Path

_ASSETS = Path(__file__).resolve().parents[1] / "packages/eval/src/context_eval/workbench_assets"


def test_channel_receipts_and_filter_visibility():
    script = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const stub = {addEventListener() {}};
const env = {window:stub, document:stub, STATE:{selectedChannel:"clipboard", tab:"channels"}};
vm.createContext(env);
vm.runInContext(require('node:fs').readFileSync('channels.js','utf8'),env);
const messages=[], loads=[];
let result={ok:true,report:{status:"degraded",created:3,has_gaps:true}};
Object.assign(env, {
  fetch:async()=>({ok:result.ok,json:async()=>result}),
  showToast:text=>messages.push(text), loadChannels:async()=>{},
  loadSourceRawStream:async src=>loads.push(src), _collectorDisplayName:()=>"Browser",
  _closeAllChannelPopovers:()=>false
});
(async()=>{
  await env.triggerFirstPartyChannelSync("browser","browser");
  assert.deepEqual(loads,[]);
  assert.doesNotMatch(messages.pop(), /同步完成/);
  const channel={collector_name:"browser",source:"browser"};
  assert.equal((await env._warehouseSyncOne(channel)).ok,false);
  result={ok:true,report:{status:"ok",skipped_errors:1}};
  assert.equal((await env._warehouseSyncOne(channel)).ok,false);
  result={ok:false};
  await env.triggerChannelSync("browser");
  assert.doesNotMatch(messages.pop(), /同步完成/);
  result={ok:true};
  assert.equal((await env._warehouseSyncOne(channel)).ok,false);
  result={ok:true,report:{status:"ok",created:1}};
  env.STATE.selectedChannel="browser";
  await env.triggerFirstPartyChannelSync("browser","browser");
  assert.deepEqual(loads,["browser"]);
  assert.match(messages.pop(), /同步完成/);
  env.STATE.rawStreamSub="picture";
  env.STATE.clipboardTab="history";
  env.setClipboardTab("saved");
  assert.equal(env.STATE.rawStreamSub,"all");
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
    subprocess.run(["node", "-e", script], cwd=_ASSETS, timeout=15, check=True)


def test_unchanged_todo_poll_keeps_the_open_detail():
    script = r"""
const assert=require("node:assert/strict");
const code=require('node:fs').readFileSync('todos.js','utf8');
const block=code.slice(code.indexOf("async function showDetail("),code.indexOf("function taskActions("));
const STATE={tab:'todos'}, selected='fixture', data={items:[]}, active=['running'];
const detail=c=>c.title, taskPath=id=>id;
let focus=0, poll, writes=0, next={id:selected,title:'title',attempts:[],status:'running'};
let current={...next};
const page={set innerHTML(value){ writes++; }};
const $=()=>page, api=async()=>({...next}), setTimeout=()=>null;
const load=eval('('+block.trim()+')');
(async()=>{
  await load(selected,true);
  assert.equal(writes,0);
  next={...next,status:'done'};
  await load(selected,true);
  assert.equal(writes,1);
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
    subprocess.run(["node", "-e", script], cwd=_ASSETS, timeout=15, check=True)


def test_out_of_order_channel_responses_cannot_restore_old_selections():
    script = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const stub = {addEventListener() {}};
const state = {previewSessionId:'fixture',distillData:{items:[{raw_id:'previous'}]},distillChecked:{previous:true}};
const requests = [];
const env = {window:stub,document:stub,STATE:state,URLSearchParams,
  fetch:path=>new Promise(resolve=>requests.push(body=>resolve({ok:true,json:async()=>body})))};
vm.createContext(env);
vm.runInContext(require('node:fs').readFileSync('channels.js','utf8'),env);
Object.assign(env,{renderChannels(){},renderSidebar(){},showToast(){},loadWarehouse:async()=>{}});
(async()=>{
  const older=env.openConnectorDistill('fixture','all',30);
  const current=env.openConnectorDistill('fixture','session',7);
  const disabledDuringLoad=!state.distillData && !Object.keys(state.distillChecked).length;
  requests[1]({items:[{raw_id:'current'}]});
  await current;
  requests[0]({items:[{raw_id:'old'}]});
  await older;
  const previous=env.loadChannels(), latest=env.loadChannels();
  requests[3]({channels:[{enabled:false}]});
  await latest;
  requests[2]({channels:[{enabled:true}]});
  await previous;
  const oldPolicy=env._refreshVoiceICloudModalData(), saved=env._saveVoiceICloudPolicy({keep_local_days:7});
  requests[5]({policy:{keep_local_days:7}});
  await saved;
  requests[4]({policy:{keep_local_days:30}});
  await oldPolicy;
  assert.deepEqual([disabledDuringLoad,state.distillData.items[0].raw_id,...Object.keys(state.distillChecked),
     state.channels.channels[0].enabled,state.voiceICloud.keep_local_days],[true,"current","current",false,7]);
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
    subprocess.run(["node", "-e", script], cwd=_ASSETS, timeout=15, check=True)


def test_distill_review_skips_private_evidence_and_preserves_owner_edits():
    script = r"""
const assert = require("node:assert/strict");
const vm = require("node:vm");
const {JSDOM} = require("jsdom");
const page = new JSDOM('<main></main>', {url:"http://localhost/"});
const document = page.window.document;
const items = [
  {raw_id:'a',privacy_tier:'local_only',can_distill:false,title:'Private',raw_text:'Do not copy',session_id:'private'},
  {raw_id:'b',scope:'global',privacy_tier:'shareable',can_distill:true,title:'Morning',raw_text:'Morning train',body:'Take the train.'},
  {raw_id:'c',scope:'global',privacy_tier:'redacted',can_distill:true,title:'Case',raw_text:'Sensitive',body:'Carry a case.'},
];
const state = {distillData:{storage:'markdown',items},distillChecked:{},distillScope:'all',showChatDistill:true};
const alerts = [], requests = [];
let clipboard;
const env = {window:page.window,document,STATE:state,URLSearchParams,
  esc:x=>String(x??''),fmtNum:String,fmtTimeShort:String,showToast:(...args)=>alerts.push(args),
  fetch:async(path,opts)=>{
    requests.push([path,JSON.parse(opts.body)]);
    return {ok:false,status:403,json:async()=>({detail:'Review the source'})};
  }};
vm.createContext(env);
vm.runInContext(require('node:fs').readFileSync(process.argv[1],"utf8"),env);
env.copyTextVal = text=>{clipboard=text;};
env.renderChannels = ()=>{document.querySelector("main").innerHTML =
  env.renderConnectorDistillDrawer({product_name:'Sample',source:'im.demo'},null);};
(async()=>{
  env.renderChannels();
  assert.ok(document.querySelector('[data-ch-distill-toggle="a"]').disabled);
  assert.ok(document.querySelector('[data-session-id="private"]'));
  document.getElementById("dst_1_review").open=true;
  document.getElementById("dst_1_title").value="Owner change";
  env.distillSelectAll(true);
  assert.deepEqual(Object.keys(state.distillChecked),['b','c']);
  assert.equal(document.getElementById("dst_1_title").value,"Owner change");
  assert.ok(document.getElementById("dst_1_review").open);
  assert.equal(document.querySelector('select[id$="_priv"]'),null);
  env.copyDistillPromptForAgent('sample','');
  assert.match(clipboard,/Morning train/);
  assert.doesNotMatch(clipboard,/Do not copy|Sensitive/);
  document.getElementById("dst_1_title").value="";
  await env.commitDistilledMemories("im.demo");
  assert.equal(requests.length,0);
  assert.equal(document.activeElement.id,"dst_1_title");
  document.getElementById("dst_1_title").value="Owner change";
  await Promise.all([env.commitDistilledMemories("im.demo"),env.commitDistilledMemories("im.demo")]);
  assert.equal(requests.length,1);
  assert.equal(requests[0][0],"/api/channels/chat/distill");
  assert.deepEqual(requests[0][1].items.map(x=>x.title),["Owner change","Case"]);
  assert.ok(requests[0][1].items.every(x=>!("privacy_tier" in x)));
  assert.equal(alerts.at(-1)[0],"Review the source");
  assert.ok(!document.querySelector('[data-ch-action="commit-distill"]').disabled);
  document.querySelector("main").innerHTML='<article data-event-id="a"><button data-event-id="a" data-ch-action="promote-raw"></button></article>';
  env._showSourceSaveError({status:403},{detail:'Review'},"promote-raw","a");
  alerts.at(-1)[1].onAction();
  assert.equal(document.activeElement.dataset.eventId,"a");
  assert.equal(requests.length,1);
  page.window.close();
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
    subprocess.run(
        ["node", "-e", script, str(_ASSETS / "channels.js")],
        cwd=Path(__file__).resolve().parents[1] / "extensions" / "browser",
        timeout=15, check=True,
    )
