"""Local experience harness shares the real Workbench UI and API, never a live host."""

import json
import runpy
import sqlite3
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from context_hub import replay_guards

TOOLS = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/try_work_inventory.py"))
BASE = "http://127.0.0.1:19872"
ACCESS = {"Origin": BASE, "X-Raw-Memory-Workbench": "todos", "X-Local-Trial": "fixture"}


def test_demo_is_scoped_to_loopback_and_one_local_trial(tmp_path):
    app = TOOLS["create_trial"](tmp_path, "fixture")
    with TestClient(app, base_url=BASE) as client:
        shell = client.get("/")
        assert 'data-trial="demo"' in shell.text
        assert "frame-ancestors 'none'" in shell.headers["Content-Security-Policy"]
        assert "window.openWorkInventory" in client.get("/trial.js").text
        assert ".td-rail" in client.get("/style.css").text
        for headers in ({}, {"X-Local-Trial": "other"}, {"Origin": "null"}, {"Host": "bad"}):
            request = dict(ACCESS, **headers) if headers else {}
            assert client.get("/api/todos", headers=request).status_code == 403
        client.headers.update(ACCESS)
        assert client.get("/api/vault/status").status_code == 404
        assert client.get("/api/todos").headers["Cache-Control"] == "no-store"
        result = client.post("/api/todos/leads/search", json={"query": "打样"})
        assert result.headers["Cache-Control"] == "no-store"
        assert result.json()["total"] == 1 and "偏暗" in result.json()["items"][0]["text"]
        assert client.post("/api/todos/leads/search", json={"query": "x" * 121}).status_code == 422
        items = client.get("/api/todos?history=true").json()["items"]
        assert {c["status"] for c in items} == {"agent", "cancelled", "waiting", "verify", "reported"}
        picks = client.post("/api/todos/reviews", json={}).json()
        assert [r["reason"] for r in picks["items"]] == ["decision", "blocked", "reported_delivery"]
        assert len({r["project"] for r in picks["items"]}) == 2
        task = next(c for c in items if c["status"] == "agent")
        path = "/api/todos/" + task["id"]
        target = client.get(path).json()["targets"]["items"][0]
        preview = client.post(
            path + "/preview", json={"handle": target["handle"], "version": task["version"]}
        ).json()
        assert preview["target"]["session_id"] == "paper-A"
        assert "只保留第二条" in preview["material"]
        assert client.post(path + "/discard", json={"token": preview["token"]}).is_success
        assert client.get(path).json()["attempts"] == []


def test_poster_fixture_cannot_target_a_personal_hub_or_arbitrary_thread(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "host"))
    sandbox = tmp_path / "poster"
    (sandbox / "workspace").mkdir(parents=True)
    manifest = sandbox / "sample.txt"
    manifest.write_text("../elsewhere.jsonl\nsecond.jsonl\n")
    with pytest.raises(ValueError, match="mutually exclusive"):
        TOOLS["create_trial"](tmp_path, "ticket", source=tmp_path, poster=sandbox)
    with pytest.raises(ValueError, match="Invalid poster thread path"):
        TOOLS["poster_example"](sandbox)
    session = tmp_path / "host" / "sessions"
    session.mkdir(parents=True)
    (session / "first.jsonl").write_text("{}\n")
    (session / "second.jsonl").write_text("{}\n")
    manifest.write_text("first.jsonl\nsecond.jsonl\n")
    with pytest.raises(ValueError, match="example has changed"):
        TOOLS["poster_example"](sandbox)
    (sandbox / "workspace" / "unexpected").write_text("")
    with pytest.raises(ValueError, match="isolated"):
        TOOLS["poster_example"](sandbox)
    assert not (sandbox / "local-board").exists()


def test_filtered_handoff_keeps_the_result_on_the_selected_card(tmp_path):
    """An Agent-filtered card gets a receipt from another window. No synthetic send."""
    app = TOOLS["create_trial"](tmp_path, "fixture")
    with TestClient(app, base_url=BASE, headers=ACCESS) as client:
        listing = client.get("/api/todos?history=true").json()
        task = next(c for c in listing["items"] if c["status"] == "agent")
        path = "/api/todos/" + task["id"]
        detail = client.get(path).json()
        original = next(t for t in detail["targets"]["items"] if t["mode"] == "original")
        leads = client.post("/api/todos/leads/search", json={"query": "打样"}).json()
        lead_path = "/api/todos/leads/" + leads["items"][0]["key"]
        assert client.get(lead_path, params={"nearby": False}).status_code == 422
        reads = {
            answer: client.get(lead_path, params={"answer": answer, "offset": 0}).json()
            for answer in ("false", "true")
        }
        preview = client.post(path + "/preview", json={
            "handle": original["handle"], "version": task["version"],
        }).json()
        data = {
            "html": client.get("/").text, "script": client.get("/trial.js").text,
            "listing": listing, "detail": detail, "preview": preview,
            "leads": leads, "leadPath": lead_path, "reads": reads,
        }
    app.state.board.hub.close()
    root = Path(__file__).resolve().parents[1]
    common = subprocess.check_output(["git", "rev-parse", "--git-common-dir"], cwd=root, text=True)
    modules = [str(p / "extensions/browser") for p in (root, (root / common.strip()).resolve().parent)]
    script = r"""
const assert = require("node:assert/strict");
const f = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
const { JSDOM } = require(require.resolve("jsdom", {paths:f.paths}));
const w = new JSDOM(f.html, { runScripts:"outside-only" }).window;
const find = sel => w.document.querySelector(sel);
let sends = 0, received = false, changes = 0;
w.fetch = async path => {
  if (path.endsWith("/confirm")) sends++;
  if (path.endsWith("/action")) changes++;
  const change = received ? {version:f.detail.version + 1, status:"review", can_dispatch:false} : {};
  const card = {...f.detail, ...change};
  if (received) card.attempts = [{status:"review", artifact:"approved sample?", accepted:true}];
  let value;
  if (path.endsWith("?history=true")) value = {...f.listing, items:[card]};
  else if (path.endsWith("/leads/search")) value = f.leads;
  else if (path.startsWith(f.leadPath+"?")) {
    const args=new URLSearchParams(path.split("?")[1]);
    assert.deepEqual([...args.keys()].sort(),["answer","offset"]);
    assert.equal(args.get("offset"),"0");
    value=f.reads[args.get("answer")];
  } else if (path.endsWith("/preview")) value = f.preview;
  else if (path.endsWith("/discard")) value = {discarded:true};
  else if (path.endsWith("/"+card.id)) value = card;
  else throw Error("Unexpected request");
  return {ok:true, json:async()=>structuredClone(value)};
};
const flush = () => new Promise(r=>setImmediate(r));
(async () => {
  w.eval(f.script);
  await flush();
  for (const [key,value] of [["project",f.detail.project],["status","agent"]]) {
    const input = find("[data-filter="+key+"]");
    input.value=value;
    input.dispatchEvent(new w.Event("change",{bubbles:true}));
    await flush();
  }
  assert.match(find("#td-work").textContent,/Agent 候选/);
  const selected=()=>find('.td-row[aria-current="true"] strong').textContent;
  assert.equal(selected(),f.detail.next_step);
  assert.equal(find(".td-detail h2").textContent, f.detail.next_step);
  assert.ok(find(".td-original").textContent.includes(f.detail.title));
  assert.equal(find(".td-detail .td-next"),null);
  const press=async op=>{
    const button=find("dialog[open] [data-td="+op+"]") || find("[data-td="+op+"]");
    assert(button,op); button.click(); await flush();
  };
  assert.deepEqual(Array.from(w.document.querySelectorAll(".td-task-actions button"),b=>b.dataset.td),
    ["resume","take","manage"]);
  await press("manage");
  for (const op of ["choose","edit","wait","merge","split","ignore","cancel","done"])
    assert(find("dialog [data-td="+op+"]"),op);
  await press("done");
  assert.equal(find("dialog [data-td=decide]").textContent,"确认完成");
  assert.ok(find("dialog").textContent.includes(f.detail.next_step));
  await press("close");
  assert.equal(changes,0);
  const originals=find("#td-work details.td-originals");
  assert(!originals.open);
  originals.querySelector("summary").click();
  assert(originals.open && originals.querySelector("[data-td=evidence]"));
  for (const [op,text] of [["lead-raw","纸张颜色为什么还偏暗？"],["lead-reply","可以先比对打样记录。"]]) {
    await press("tools");
    await press("leads");
    await press(op);
    assert.equal(find("dialog pre")?.textContent,text);
    await press("close");
  }
  const fetch=w.fetch;
  let finishPreview,discarded=0;
  w.fetch=async (path,opts)=>{
    if (path.endsWith("/preview")) await new Promise(resolve=>{finishPreview=resolve;});
    if (path.endsWith("/discard")) discarded++;
    return fetch(path,opts);
  };
  await press("resume");
  await press("close");
  await press("manage");
  assert.ok(find("dialog [data-td=edit]"));
  finishPreview(); await flush();
  assert.equal(discarded,1);
  assert(!find("dialog [data-td=send]"));
  assert.ok(find("dialog [data-td=edit]"));
  await press("close");
  w.fetch=fetch;
  for (const action of ["resume","send"]) {
    find("[data-td="+action+"]").click();
    await flush();
  }
  assert.equal(sends,0);
  assert.match(find("dialog").textContent,/亲自确认/);
  find("dialog [data-td=close]").click();
  await flush();
  received=true;
  w.openWorkInventory();
  await flush();
  assert.equal(find("[data-filter=status]").value,"");
  assert.equal(find("[data-filter=project]").value,f.detail.project);
  assert.equal(find('.td-row[aria-current="true"]').dataset.id,f.detail.id);
  assert.equal(find(".td-result").textContent,"approved sample?");
  await press("done");
  assert.equal(find("dialog [data-td=decide]").textContent,"确认验收");
  await press("close");
  assert.equal(changes,0);
  assert.equal(sends,0);
})().catch(err=>{ console.error(err); process.exitCode=1; }).finally(()=>w.close());
"""
    subprocess.run(
        ["node", "-e", script], input=json.dumps(dict(data, paths=modules)),
        text=True, check=True, timeout=20, cwd=root,
    )


def test_review_can_ignore_one_card_without_losing_place_or_confirmation(tmp_path):
    """Confirm one card, keep scope, and move to the adjacent filtered card."""
    app = TOOLS["create_trial"](tmp_path, "fixture")
    with TestClient(app, base_url=BASE, headers=ACCESS) as client:
        listing = client.get("/api/todos?history=true").json()
        task = next(c for c in listing["items"] if c["status"] == "verify")
        data = {
            "html": client.get("/").text, "script": client.get("/trial.js").text,
            "listing": listing, "detail": client.get("/api/todos/" + task["id"]).json(),
        }
    app.state.board.hub.close()
    root = Path(__file__).resolve().parents[1]
    common = subprocess.check_output(["git", "rev-parse", "--git-common-dir"], cwd=root, text=True)
    data["paths"] = [str(p / "extensions/browser") for p in (root, (root / common.strip()).resolve().parent)]
    script = r"""
const assert = require("node:assert/strict");
const f = JSON.parse(require("node:fs").readFileSync(0,"utf8"));
const {JSDOM} = require(require.resolve("jsdom",{paths:f.paths}));
const w = new JSDOM(f.html,{runScripts:"outside-only"}).window;
const find = s => w.document.querySelector(s);
const items = ["first","middle","other","last"].map(id=>({...f.detail,id,title:id,
  project:id==="other"?"Other":"This",status:id==="last"?"reported":"verify"}));
const changes = [];
const when = (min,sec=0) => new Date(2026, 7, 4, 10, min,sec).toISOString();
let pendingCoverage,failCoverage=false,pendingBrief,failBrief=false,pendingRead,failRead=false;
let historyAvailable=true,firstCalls=0,answerChanged=false,failReview=false,scopedCalls=0,globalCalls=0,batches=0;
let briefCalls=[],briefReadCalls=[];
w.fetch = async (path,opts) => {
  let value;
  if (path.endsWith("?history=true")) value = {...f.listing,items};
  else if (path.endsWith("/reviews")) {
    assert.deepEqual(JSON.parse(opts.body),{project:"This"});
    firstCalls++;
    if (failReview) return {ok:false,status:403,json:async()=>({})};
    const side=(id,quote)=>({id,stamp:"a".repeat(64),quote,partial:false});
    const row={task_id:"first",version:f.detail.version,reason:"decision",project:"This",at_ms:Date.now(),
      request:side("ev_one","Proof on paper"),reply:side("ev_two","<img src=x> check the price")};
    value={state:"ready",as_of_ms:Date.now(),hours:72,items:answerChanged?[]:[row]};
  } else if (path.endsWith("/brief")) {
    const scope=opts.method==="POST"?JSON.parse(opts.body).project:"";
    if (opts.method==="POST") assert.deepEqual(JSON.parse(opts.body),{project:scope});
    else assert.equal(opts.body,undefined);
    briefCalls.push(scope);
    const shouldFail=failBrief;
    if (pendingBrief) { const gate=pendingBrief; pendingBrief=null; await gate; }
    if (shouldFail) return {ok:false,status:403,json:async()=>({})};
    value={as_of_ms:Date.now(),items:scope?[
      {id:"demo",stamp:"pin",type:"meeting",title:"Scoped meeting",at:when(0),until:when(30),overlaps:["peer"]},
      {id:"peer",type:"tentative",title:"Review",at:when(20),until:when(50),overlaps:["demo"]},
      {id:"later",type:"meeting",title:"Later",at:when(55),until:when(75),overlaps:["unavailable"]},
      {id:"quick",type:"meeting",title:"Check",at:when(80,5),until:when(80,33),overlaps:["tiny"]},
      {id:"tiny",type:"meeting",title:"Fold",at:when(80,30),until:when(80,55),overlaps:["quick"]},
    ]:[
      {id:"global",stamp:"allpin",type:"meeting",title:"All projects meeting",at:when(0),until:when(30),overlaps:[]},
    ]};
  } else if (path.endsWith("/coverage")) {
    if (opts.method==="POST") {
      assert.deepEqual(JSON.parse(opts.body),{project:"This"});
      scopedCalls++;
      if (failCoverage) return {ok:false,status:403,json:async()=>({})};
      if (pendingCoverage) await pendingCoverage;
    } else globalCalls++;
    value={since_ms:Date.now()-60000,as_of_ms:Date.now(),collectors:[],channels:historyAvailable?
      [{source:"calendar.team",connector:"team",available:1,withheld:0,days_utc:[1,2],unobserved_days_utc:[]},
       {source:"calendar.team",connector:"<img src=x>",available:2,withheld:0,days_utc:[2],unobserved_days_utc:[]}]:[]};
  } else if (path.endsWith("/batches?limit=6")) {
    batches++;
    value={total:0,items:[]};
  } else if (path.endsWith("/brief/read")) {
    const req=JSON.parse(opts.body);
    briefReadCalls.push(req);
    const shouldFail=failRead;
    if (pendingRead) { const gate=pendingRead; pendingRead=null; await gate; }
    if (shouldFail) return {ok:false,status:403,json:async()=>({})};
    if (req.project) {
      assert.deepEqual(req,{id:"demo",stamp:"pin",offset:0,project:"This"});
      value={text:"Scoped source",source:"fixture"};
    } else {
      assert.deepEqual(req,{id:"global",stamp:"allpin",offset:0});
      value={text:"Global source",source:"fixture"};
    }
  } else if (path.endsWith("/action")) {
    const item = items.find(v=>path.endsWith("/"+v.id+"/action"));
    const action = JSON.parse(opts.body);
    assert.deepEqual(action,{op:"ignore",version:item.version});
    item.status="ignored";
    changes.push(item.id);
    value={id:item.id};
  } else value=items.find(v=>path.endsWith("/"+v.id));
  assert.ok(value);
  return {ok:true,json:async()=>structuredClone(value)};
};
const tick = ()=>new Promise(resolve=>setImmediate(resolve));
const click = async sel=>{assert.ok(find(sel),sel);find(sel).click();await tick();};
const chosen = ()=>find('.td-row[aria-current="true"]')?.dataset.id;
(async ()=>{
  w.eval(f.script);
  await tick();
  const project = find("[data-filter=project]");
  project.value="This";
  project.dispatchEvent(new w.Event("change",{bubbles:true}));
  await tick();
  const tools=find("[data-td=tools]");
  const panel=find("#"+tools.getAttribute("aria-controls"));
  assert(panel.hidden && panel.querySelector("[data-td=leads]"));
  await click("[data-td=tools]");
  assert(!panel.hidden && tools.getAttribute("aria-expanded")==="true");
  const coverage=panel.querySelector("[data-td=coverage]");
  coverage.focus();
  coverage.dispatchEvent(new w.KeyboardEvent("keydown",{key:"Escape",bubbles:true}));
  assert(panel.hidden && tools.getAttribute("aria-expanded")==="false");
  assert.equal(w.document.activeElement,tools);
  assert.equal(firstCalls,0);
  await click("[data-td=reviews]");
  assert.match(find("dialog").textContent,/This.*72/);
  assert.match(find("dialog").textContent,/Proof on paper/);
  assert.match(find("dialog").textContent,/<img src=x> check the price/);
  assert.equal(find("dialog img"),null);
  answerChanged=true;
  await click("dialog [data-td=review-pick]");
  assert.equal(firstCalls,2);
  assert.doesNotMatch(find("dialog").textContent,/Proof on paper|check the price/);
  assert.match(find("dialog").textContent,/变化|更新/);
  failReview=true;
  await click("dialog [data-td=reviews]");
  assert.match(find("dialog").textContent,/无权访问/);
  assert.doesNotMatch(find("dialog").textContent,/正在核对/);
  assert.ok(find("dialog [data-td=reviews]"));
  failReview=false;
  await click("dialog [data-td=close]");
  assert.equal(find("[data-filter=project]").value,"This");
  await click("[data-td=brief]");
  assert.match(find("dialog").textContent,/This.*更新于/);
  assert.match(find("dialog").textContent,/跨项目/);
  assert.equal(find("dialog .td-brief-intro details").open,false);
  assert.equal(find("dialog .td-brief-item").tagName,"BUTTON");
  assert.equal(find("dialog .td-brief-item").dataset.td,"brief-read");
  assert.equal(w.document.querySelectorAll("dialog .td-overlap").length,4);
  assert.match(find("dialog").textContent,/11:20.*不足 1 分钟/);
  assert.doesNotMatch(find("dialog").textContent,/11:20\s*–\s*11:20/);
  assert.match(find("dialog .td-overlap").textContent,/10:20.*10:30/);
  const setProject=value=>{
    const select=find("[data-filter=project]");
    select.value=value;
    select.dispatchEvent(new w.Event("change",{bubbles:true}));
  };
  // A background list change cannot broaden a project brief to the whole device.
  setProject("");
  await click('dialog [data-td=coverage]');
  setProject("This");
  assert.equal(scopedCalls,1);
  assert.equal(globalCalls+batches,0);
  assert.match(find("dialog").textContent,/This/);
  assert.match(find("dialog").textContent,/3可读记录.*1来源.*2有记录日/s);
  assert.doesNotMatch(find("dialog").textContent,/整理进度|原始归档|采集器/);
  assert(!find('dialog [data-td="restart"]'));
  assert(!find('dialog img'));
  assert.doesNotMatch(find("dialog").textContent,/没有可读的日历|未读到.*日历/);
  assert.match(find("dialog").textContent,/未来/);
  await click('dialog [data-td=close]');
  historyAvailable=false;
  await click('[data-td=tools]');
  await click('[data-td=coverage]');
  assert(panel.hidden);
  assert.equal(scopedCalls,2);
  assert.equal(globalCalls+batches,0);
  assert.match(find("dialog").textContent,/未读到.*日历/);
  assert.match(find("dialog").textContent,/未来/);
  await click('dialog [data-td=coverage-all]');
  assert.equal(globalCalls,1);
  assert.equal(batches,1);
  assert.match(find("dialog").textContent,/整.*进度/);
  assert(find('dialog [data-td="restart"]'));
  await click('dialog [data-td=restart]');
  assert.match(find('dialog').textContent,/保留手动纠正/);
  assert(find('dialog [data-td="confirm-restart"]'));
  await click('dialog [data-td=close]');
  assert.equal(find('[data-filter=project]').value,'This');
  failCoverage=true;
  await click("[data-td=tools]");
  await click("[data-td=coverage]");
  assert.match(find("dialog").textContent,/无权访问/);
  assert.doesNotMatch(find("dialog").textContent,/正在核对|全库/);
  await click('dialog [data-td=close]');
  failCoverage=false;
  let finish;
  pendingCoverage=new Promise(resolve=>{finish=resolve;});
  await click("[data-td=tools]");
  await click("[data-td=coverage]");
  await click("dialog [data-td=close]");
  // Closing a pending read must release its UI, even if the server never replies.
  await click("[data-td=brief]");
  assert.match(find("dialog").textContent,/Scoped meeting/);
  finish(); await tick();
  assert.match(find("dialog").textContent,/Scoped meeting/);
  await click("dialog [data-td=close]");
  assert(!find("dialog[open]"));
  assert.equal(scopedCalls,4);
  assert.equal(globalCalls+batches,2);
  briefCalls=[]; briefReadCalls=[];
  await click("[data-td=brief]");
  assert.deepEqual(briefCalls,["This"]);
  // Background selector change must not broaden an open project brief on refresh, evidence read, or return.
  setProject("");
  await click("dialog [data-td=brief]");
  assert.deepEqual(briefCalls,["This","This"]);
  assert.match(find("dialog").textContent,/This.*更新于/);
  assert.doesNotMatch(find("dialog").textContent,/All projects meeting/);
  await click("dialog [data-td=brief-read]");
  assert.equal(briefReadCalls.length,1);
  assert.equal(briefReadCalls[0].project,"This");
  assert.match(find("dialog").textContent,/Scoped source/);
  await click("dialog [data-td=brief]");
  assert.deepEqual(briefCalls,["This","This","This"]);
  assert.equal(w.document.activeElement,find("dialog .td-brief-item"));
  assert.match(find("dialog").textContent,/This.*更新于/);
  assert.match(find("dialog").textContent,/Scoped meeting/);
  // Failed evidence read stops loading, offers retry and back to the same brief, and both recover cleanly.
  failRead=true;
  await click("dialog [data-td=brief-read]");
  assert.match(find("dialog").textContent,/无权访问/);
  assert.doesNotMatch(find("dialog").textContent,/正在核对/);
  assert.ok(find("dialog [data-td=brief-read]"));
  assert.equal(find("dialog [data-td=brief]")?.dataset.from,"brief");
  failRead=false;
  await click("dialog [data-td=brief-read]");
  assert.equal(briefReadCalls.length,3);
  assert.equal(briefReadCalls[2].project,"This");
  assert.match(find("dialog").textContent,/Scoped source/);
  await click("dialog [data-td=brief]");
  failRead=true;
  await click("dialog [data-td=brief-read]");
  assert.match(find("dialog").textContent,/无权访问/);
  failRead=false;
  await click("dialog [data-td=brief]");
  assert.deepEqual(briefCalls,["This","This","This","This","This"]);
  assert.match(find("dialog").textContent,/This.*更新于/);
  assert.match(find("dialog").textContent,/Scoped meeting/);
  await click("dialog [data-td=close]");
  // Unfiltered brief behavior remains intact when opened with no project selected.
  await click("[data-td=brief]");
  assert.equal(briefCalls.at(-1),"");
  assert.match(find("dialog").textContent,/全部项目.*更新于/);
  assert.match(find("dialog").textContent,/All projects meeting/);
  await click("dialog [data-td=brief-read]");
  assert.equal(briefReadCalls.at(-1).project,undefined);
  assert.match(find("dialog").textContent,/Global source/);
  await click("dialog [data-td=brief]");
  assert.equal(briefCalls.at(-1),"");
  assert.match(find("dialog").textContent,/全部项目.*更新于/);
  await click("dialog [data-td=close]");
  // Late success or error after close or close+reopen must not reopen, alert, or overwrite newer state.
  setProject("This");
  await tick();
  await click("[data-td=brief]");
  let finishRead;
  pendingRead=new Promise(resolve=>{finishRead=resolve;});
  await click("dialog [data-td=brief-read]");
  await click("dialog [data-td=close]");
  finishRead(); await tick();
  assert(!find("dialog[open]"));
  assert.equal(find("#td-notice").hidden,true);
  await click("[data-td=brief]");
  let finishReadErr;
  pendingRead=new Promise(resolve=>{finishReadErr=resolve;});
  failRead=true;
  await click("dialog [data-td=brief-read]");
  failRead=false;
  await click("dialog [data-td=close]");
  setProject("");
  await click("[data-td=brief]");
  assert.match(find("dialog").textContent,/All projects meeting/);
  finishReadErr(); await tick();
  assert.match(find("dialog").textContent,/All projects meeting/);
  assert.doesNotMatch(find("dialog").textContent,/无权访问/);
  assert.equal(find("#td-notice").hidden,true);
  await click("dialog [data-td=close]");
  setProject("This");
  await tick();
  let finishBrief;
  pendingBrief=new Promise(resolve=>{finishBrief=resolve;});
  await click("[data-td=brief]");
  await click("dialog [data-td=close]");
  setProject("");
  await click("[data-td=brief]");
  assert.match(find("dialog").textContent,/All projects meeting/);
  finishBrief(); await tick();
  assert.match(find("dialog").textContent,/All projects meeting/);
  assert.doesNotMatch(find("dialog").textContent,/Scoped meeting/);
  await click("dialog [data-td=brief-read]");
  assert.equal(briefReadCalls.at(-1).project,undefined);
  assert.match(find("dialog").textContent,/Global source/);
  await click("dialog [data-td=close]");
  let finishBriefErr;
  pendingBrief=new Promise(resolve=>{finishBriefErr=resolve;});
  failBrief=true;
  await click("[data-td=brief]");
  failBrief=false;
  await click("dialog [data-td=close]");
  finishBriefErr(); await tick();
  assert(!find("dialog[open]"));
  assert.equal(find("#td-notice").hidden,true);
  setProject("This");
  await tick();
  await click('[data-id="middle"]');
  assert.equal(w.document.activeElement,find("#td-work"));
  await click('#td-work [data-td=back]');
  assert.equal(w.document.activeElement,find('[data-id="middle"]'));
  await click('[data-id="middle"]');
  await click('#td-work [data-td="ignore"]');
  assert.match(find("dialog").textContent,/确认忽略/);
  await click('dialog [data-td="close"]');
  assert.deepEqual(changes,[]);
  assert.equal(chosen(),"middle");
  for (const expected of ["last","first",undefined]) {
    await click("#td-work [data-td=ignore]");
    await click("dialog [data-td=decide]");
    assert.equal(chosen(),expected);
    assert.equal(find("[data-filter=project]").value,"This");
    assert.equal(find('[data-mode=verify]').getAttribute("aria-pressed"),"true");
  }
  assert.deepEqual(changes,["middle","last","first"]);
  await click('[data-mode=all]');
  assert.ok(find("#td-work [data-td=reopen]"));
  const previous=find("#td-work .td-detail");
  const field=find("#td-search");
  field.value=chosen();
  field.dispatchEvent(new w.Event("input",{bubbles:true}));
  await tick();
  assert.equal(find("#td-work .td-detail"),previous,"stable selection must preserve detail");
  const fetch=w.fetch;
  w.fetch=async (path,opts)=>path.includes("/leads")?{ok:false,status:403,json:async()=>({})}:fetch(path,opts);
  await click("[data-td=tools]");
  await click("[data-td=leads]");
  assert.match(find("dialog").textContent,/无权访问/);
  assert.doesNotMatch(find("dialog").textContent,/正在核对/);
  await click("dialog [data-td=close]");
  w.fetch=async (path,opts)=>path.endsWith("?history=true")?{ok:false,status:403,json:async()=>({})}:fetch(path,opts);
  w.closeWorkInventory(); w.openWorkInventory(); await tick();
  await click("[data-td=tools]");
  await click("[data-td=leads]");
  assert.match(find("dialog").textContent,/请先读取事项清单/);
  assert.ok(find("dialog [data-td=reload]"));
})().catch(e=>{console.error(e);process.exitCode=1;}).finally(()=>w.close());
"""
    subprocess.run(
        ["node", "-e", script], input=json.dumps(data), text=True, check=True, timeout=20, cwd=root,
    )


def test_legacy_replay_cannot_write_to_source_or_call_any_host(tmp_path):
    source, scratch = tmp_path / "existing", tmp_path / "trial"
    hub = TOOLS["demonstration"](source).hub
    hub.delete_raw("ev_sample_0")
    hub.close()
    with sqlite3.connect(source / "hub.sqlite3") as conn:
        for name in ("conversation_boundaries", "context_changes", "context_cursor_key"):
            conn.execute("DROP TABLE " + name)
    conn.close()
    before = {p: p.read_bytes() for p in source.rglob("*") if p.is_file()}
    app = TOOLS["create_trial"](scratch, "fixture", source)
    store = app.state.board.hub
    assert store.read_only
    with store.read_snapshot() as conn:
        assert replay_guards.gaps(conn, "proof-A")
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM raw_events")
    with TestClient(app, base_url=BASE, headers=ACCESS) as client:
        assert 'data-trial="local"' in client.get("/").text
        assert client.get("/api/todos").json()["items"] == []
        assert client.get("/api/todos/coverage").status_code == 200
        while client.post("/api/todos/scan", json={}).json()["more"]:
            pass
        tasks = client.get("/api/todos").json()["items"]
        assert tasks and not any(t["can_dispatch"] for t in tasks)
        task = next(t for t in tasks if "POND-87" in t["title"])
        path = "/api/todos/" + task["id"]
        detail = client.get(path).json()
        assert detail["targets"]["items"] == [] and detail["original_check"] == "wrong_host"
        for action in ("preview", "confirm", "discard", "reconcile"):
            assert client.post(path + "/" + action, json={}).status_code == 403
        assert client.get(path + "/targets").status_code == 403
        assert client.post(
            path + "/action", json={"op": "take", "version": task["version"]}
        ).is_success
        assert not client.post("/api/todos/scan", json={}).json()["more"]
        assert client.get(path).json()["status"] == "self"
    assert (scratch / "todos/board.json").exists()
    assert all(p.read_bytes() == content for p, content in before.items())
    assert not (source / "hub.sqlite3-journal").exists()
    store.close()


def test_personal_candidate_rechecks_original_without_opening_a_host(tmp_path, monkeypatch):
    source = tmp_path / "original"
    hub = TOOLS["demonstration"](source).hub
    host = TOOLS["CodexResume"]
    monkeypatch.setattr(host, "provider", TOOLS["Example"].provider)
    monkeypatch.setattr(host, "connector", TOOLS["Example"].connector)
    monkeypatch.setattr(host, "__init__", lambda *_a, **_k: pytest.fail("No host access"))
    app = TOOLS["create_trial"](tmp_path / "scratch", "fixture", source)
    with TestClient(app, base_url=BASE, headers=ACCESS) as client:
        while client.post("/api/todos/scan", json={}).json()["more"]:
            pass
        task = next(t for t in client.get("/api/todos").json()["items"] if t["status"] == "agent")
        path = "/api/todos/" + task["id"]
        before = client.get(path).json()
        assert before["original_check"] == "indexed" and not before["can_dispatch"]
        assert before["targets"]["items"] == []
        # An unrelated turn in the original host thread becomes private.
        # A successful check must not be cached or applied to the linked thread.
        hub.ingest_event({
            "id": "ev_other_turn", "source": "ai_chat", "kind": "chat_turn",
            "actor": "self", "device_id": "local", "project": before["project"],
            "t_start": TOOLS["now_ms"](),
            "context": {
                "session_id": "paper-A", "provider": host.provider, "role": "user",
                "cwd": "/sample/poster", "origin": "user", "turn_index": 15,
            },
            "content": {"text": "unrelated private sample"},
            "privacy": {"tier": "local_only"},
            "provenance": {"connector": host.connector, "source_id": "paper-A:15"},
        })
        after = client.get(path).json()
        assert after["original_check"] == "thread_restricted"
        assert "unrelated private sample" not in str(after)
        assert not after["can_dispatch"] and after["targets"]["items"] == []
        hub.update_raw_privacy(before["anchor_id"], "local_only")
        withdrawn = client.get(path).json()
        assert withdrawn["unavailable"] and "original_check" not in withdrawn
        assert client.post(path + "/preview", json={}).status_code == 403
    app.state.board.hub.close()
    hub.close()


def test_raw_search_is_owner_scoped_and_rereads_current_pins(tmp_path):
    app = TOOLS["create_trial"](tmp_path, "fixture")
    base = "/api/todos/sources/"
    query = {"query": "另一套海报"}
    with TestClient(app, base_url=BASE) as client:
        assert client.post(base + "search", json=query).status_code == 403
        client.headers.update(ACCESS)
        assert client.get(base + "search").status_code == 405
        assert client.post(base + "search", json={"query": " "}).status_code == 400
        assert client.post(base + "search", json={"query": ".*", "limit": 26}).status_code == 422
        result = client.post(base + "search", json=query)
        assert result.headers["Cache-Control"] == "no-store"
        [item] = result.json()["items"]
        pin = item["pin"]
        assert query["query"] in client.post(base + "read", json={"pin": pin}).json()["text"]
        assert client.post(base + "read", json={"pin": pin, "nearby": True}).is_success
        wrong = dict(pin, ref="0" * 64)
        assert client.post(base + "read", json={"pin": wrong}).status_code == 409
        body = {"pin": pin, "quote": item["quote"]}
        assert client.post(base + "flag", json=dict(body, owner="agent")).status_code == 422
        assert client.post(base + "flag", json=body).is_success
        assert client.post(base + "flag", json=body).status_code == 409
        app.state.board.hub.delete_raw(pin["id"])
        assert client.post(base + "read", json={"pin": pin}).status_code == 409
        assert client.post(base + "search", json=query).json()["items"] == []


def test_owner_can_compare_archive_without_supplying_a_path_or_getting_content(
    tmp_path, monkeypatch
):
    from context_eval import workbench_todos

    app = TOOLS["create_trial"](tmp_path, "fixture")
    path = "/api/todos/sources/audit"
    with TestClient(app, base_url=BASE) as client:
        assert client.post(path, json={}).status_code == 403
        client.headers.update(ACCESS)
        assert client.post(path, json={"source": "/unrelated"}).status_code == 422
        assert client.get(path).status_code == 405
        audit = client.post(path, json={})
        assert audit.is_success and audit.headers["Cache-Control"] == "no-store"
        assert audit.json()["status"] == "consistent"
        assert audit.json()["stream_refs"] > 0
        for term in ("POND-87", "ev_sample", "湿地展板", "workspace"):
            assert term not in audit.text
        original = workbench_todos.report

        def concurrent(source, start, end):
            assert source == tmp_path
            assert end - start == 30 * 86400000
            assert client.post(path, json={}).status_code == 409
            return original(source, start, end)

        with monkeypatch.context() as m:
            m.setattr(workbench_todos, "report", concurrent)
            assert client.post(path, json={}).is_success
        assert client.post(path, json={}).is_success


def test_cli_resolves_only_its_disposable_os_temp_root(tmp_path, monkeypatch):
    import os
    import sys
    import tempfile

    from context_hub.context_audit import audit
    from context_hub.models import now_ms

    real = tmp_path / "real"
    real.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    checked = []

    def run(server, *, sockets):
        assert len(sockets) == 1
        data = server.config.app.state.board.hub.data_dir
        assert data.parent == real
        checked.append(audit(data, 0, now_ms())["status"])

    monkeypatch.setattr(tempfile, "tempdir", str(alias))
    monkeypatch.setattr(sys, "argv", ["trial"])
    monkeypatch.setattr(TOOLS["uvicorn"].Server, "run", run)
    previous = os.umask(0o077)
    try:
        TOOLS["main"]()
    finally:
        os.umask(previous)
    assert checked == ["consistent"] and not list(real.iterdir())


def test_rec361_scoped_filters_and_row_completion(tmp_path):
    """Completing B from the list must not apply to A in the inspector."""
    app = TOOLS["create_trial"](tmp_path, "fixture")
    with TestClient(app, base_url=BASE, headers=ACCESS) as client:
        data = {"html": client.get("/").text, "script": client.get("/trial.js").text}
    app.state.board.hub.close()
    root = Path(__file__).resolve().parents[1]
    common = subprocess.check_output(["git", "rev-parse", "--git-common-dir"], cwd=root, text=True)
    data["paths"] = [
        str(p / "extensions/browser") for p in (root, (root / common.strip()).resolve().parent)
    ]
    script = r"""
const assert = require("node:assert/strict");
const f = JSON.parse(require("node:fs").readFileSync(0,"utf8"));
const {JSDOM} = require(require.resolve("jsdom",{paths:f.paths}));
const w = new JSDOM(f.html,{runScripts:"outside-only"}).window;
const find = s=>w.document.querySelector(s);
const tick = ()=>new Promise(resolve=>setImmediate(resolve));
const click = async s=>{assert.ok(find(s),s);find(s).click();await tick();};
const task = {status:"self",owner:"self",project:"Paper",version:2,evidence_count:1,kinds:["project"],
    history:[],attempts:[],evidence:[],can_dispatch:false,targets:{items:[]}};
const cards = [
    {...task,id:"a",title:"Author list"},
    {...task,id:"b",title:'Cover <img src=x> " B',version:7},
    {...task,id:"c",title:"Candidate",status:"verify",proposed_ms:1700000000000},
    {...task,id:"d",title:"Busy",busy:true},
    {...task,id:"e",title:"Unconfirmed",needs_review:true},
    {...task,id:"f",title:"Conflict",conflicts:["c"]},
    {...task,id:"g",title:"Withdrawn",unavailable:true},
    {...task,id:"h",title:"Delivery",status:"reported",project:"Book"},
    {...task,id:"i",title:"No evidence",evidence_count:0},
    {...task,id:"j",title:"Waiting",status:"waiting"},
    {...task,id:"k",title:"Candidate",status:"agent"},
];
const writes=[];
w.fetch=async (path,options)=>{
  if (path.endsWith("/action")) {
    writes.push([path,JSON.parse(options.body)]);
    if (writes.length===1) {
      Object.assign(cards[1],{version:8,title:"New cover"});
      return {ok:false,status:409,json:async()=>({})};
    }
    Object.assign(cards[1],{status:"done",version:9});
    return {ok:true,json:async()=>({id:"b",version:9})};
  }
  assert.equal(options.method,"GET");
  const value=path.endsWith("?history=true") ? {items:cards,processed:20,as_of_ms:1700000000000}
    : cards.find(c=>path.endsWith("/"+c.id));
  return {ok:true,json:async()=>structuredClone(value)};
};
(async()=>{
  w.eval(f.script); await tick();
  const chosen=()=>find('.td-row[aria-current=true]').dataset.id;
  assert.equal(chosen(),"a");
  assert.equal(w.document.querySelectorAll('[data-td=finish]').length,2);
  assert.ok(find("#td-selects").hidden);
  await click("[data-td=filters]");
  const project=find("[data-filter=project]");
  project.value="Paper"; project.dispatchEvent(new w.Event("change",{bubbles:true}));
  project.dispatchEvent(new w.KeyboardEvent("keydown",{key:"Escape",bubbles:true}));
  await tick();
  assert.ok(find("#td-selects").hidden);
  assert.equal(w.document.activeElement,find("[data-td=filters]"));
  assert.equal(find(".td-scope").textContent,"Paper");
  assert.equal(find(".td-scope").hidden,false);
  const finish="[data-td=finish][data-id=b]";
  await click(finish);
  assert.equal(find("dialog h3").textContent,cards[1].title);
  assert.ok(!find("img"));
  await click("dialog [data-td=close]");
  assert.deepEqual(writes,[]);
  assert.equal(chosen(),"a");
  await click(finish);
  await click("dialog [data-td=decide]");
  assert.match(find("#td-problem").textContent,/变动/);
  assert.equal(chosen(),"a");
  assert.equal(find("dialog [data-td=decide]"),null);
  await click("dialog [data-td=reload]");
  await click(finish);
  assert.equal(find("dialog h3").textContent,"New cover");
  await click("dialog [data-td=decide]");
  assert.deepEqual(writes,[7,8].map(version=>["/api/todos/b/action",{version,op:"done"}]));
  assert.equal(chosen(),"a");
  assert.equal(find(".td-detail h2").textContent,cards[0].title);
  assert.equal(find("[data-filter=project]").value,"Paper");
  assert.ok(!find(finish));
  await click("[data-mode=verify]");
  assert.equal(chosen(),"c");
  assert.match(find(".td-row").textContent,/待定/);
  assert.equal(find("[data-td=finish]"),null);
  assert.equal(find('.td-row[data-id=h]'),null);
})().catch(e=>{console.error(e);process.exitCode=1;}).finally(()=>w.close());
"""
    subprocess.run(
        ["node", "-e", script], input=json.dumps(data), text=True, check=True, timeout=20, cwd=root,
    )
