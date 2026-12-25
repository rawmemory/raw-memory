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
