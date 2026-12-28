"""Local aggregate alerts must not manufacture loss or leak event contents."""

import json
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from context_collectors.ai_chat.web_capture import WEB_HOSTS
from context_collectors.registry import set_builtin_module_config
from context_eval.plugin_manager import PluginManager
from context_eval.workbench import _ASSETS_DIR, create_workbench_app
from context_eval.workbench_capture_alerts import summary

END = 1_800_000_000_000
DAY = 86_400_000
QUIET = {"as_of_ms": END, "paused": False, "blocked": 0, "review": 0, "setup": 0}
ENDPOINT = "/api/todos/sources/alerts"


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "private #?.sqlite3"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("""CREATE TABLE raw_events(
            t_start INTEGER,created_at INTEGER,deleted INTEGER,valid_until INTEGER,
            source TEXT,kind TEXT,event_json TEXT)""")
    return path


def add(path, at, *, content=None, web=False, deleted=0, written=None, until=None, **fields):
    doc = json.dumps({"context": fields, "content": "sensitive fixture"})
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(
            "INSERT INTO raw_events VALUES(?,?,?,?,?,?,?)",
            (
                at,
                written or at,
                deleted,
                until,
                "browser" if web else "window",
                "page_visit" if web else "window_focus",
                doc if content is None else content,
            ),
        )
        conn.commit()


def sensor(**flags):
    return {
        "source_namespace": "private.fixture",
        "enabled": True,
        "daemon_status": {"running": True, "started_at_ms": END - 900},
        "sensor_status": {
            "notif_attached": False,
            "notif_state": "accessibility_denied",
            "heartbeat_at_ms": END - 100,
            "accessibility_trusted": False,
            **flags,
        },
    }


@pytest.mark.parametrize("reverse", [True, False])
def test_ambiguous_permission_ties_and_recovery(db, reverse):
    for good in [reverse, not reverse]:
        add(db, END - 10, window_title="private" if good else "", accessibility_trusted=good)
    assert summary(db, END, []) == QUIET
    add(db, END - 6, window_title_status="access_revoked")
    assert summary(db, END, []) == {**QUIET, "blocked": 1}
    add(db, END - 5, window_title="readable")
    assert summary(db, END, []) == QUIET


def test_muted_expired_invalid_and_future(db):
    for at, fields in [
        (END - 2 * DAY - 1, {}),
        (END - 1, {"deleted": 1}),
        (END - 2, {"until": END}),
        (END - 3, {"until": "broken"}),
        (END - 4, {"written": END}),
        (END, {}),
        (END - 5, {"content": "{"}),
        (END - 6, {"content": "x" * 70000}),
    ]:
        add(db, at, accessibility_trusted=False, **fields)
    assert summary(db, END, []) == QUIET
    add(db, END - 1, accessibility_trusted=False)
    set_builtin_module_config(db.parent, "window", enabled=False)
    assert summary(db, END, []) == QUIET


def test_unknown_is_not_a_gap_and_review_needs_ten_blanks_after_baseline(db):
    for i in range(10):
        add(db, END - 100 + i, window_title="")
    assert summary(db, END, []) == QUIET
    add(db, END - 102, window_title="sensitive")
    assert summary(db, END, []) == {**QUIET, "review": 1}
    add(db, END - 100, window_title="tie")
    assert summary(db, END, []) == QUIET
    for i in range(15):
        add(db, END - 50 + i, other="unknown")
    assert summary(db, END, []) == QUIET


def test_web_offer_is_not_an_alarm_and_requires_recent_visit(db):
    host = next(iter(next(iter(WEB_HOSTS.values()))))
    add(db, END - 3 * DAY, web=True, domain=host)
    assert summary(db, END, []) == QUIET
    add(db, END - 1, web=True, domain=host.upper())
    assert summary(db, END, []) == {**QUIET, "setup": 1}
    set_builtin_module_config(db.parent, "browser", enabled=False)
    assert summary(db, END, []) == QUIET
    set_builtin_module_config(db.parent, "browser", enabled=True)
    (db.parent / "ai_web_capture.json").write_text(json.dumps({"extension_id": "b" * 32}))
    assert summary(db, END, []) == QUIET


@pytest.mark.parametrize(
    "flags",
    [
        {"notif_state": "starting"},
        {"heartbeat_at_ms": END + 1},
        {"paused": True},
        {"heartbeat_at_ms": END - 950},
        {"notif_state": "no_scope"},
        {"notif_state": "disabled"},
    ],
)
def test_ignore_stale_disabled_or_initializing_helpers(db, flags):
    assert summary(db, END, [sensor(**flags)]) == QUIET


def test_pause_no_work_and_no_sensitive_data(db):
    add(db, END - 1, accessibility_trusted=False)
    original = db.read_bytes()
    assert summary(db, END, [sensor()]) == {**QUIET, "blocked": 2}
    assert db.read_bytes() == original
    for raw in ["{", '{"paused":true}', '{"paused":"bad"}']:
        (db.parent / "privacy_pause.json").write_text(raw)
        assert summary(db.with_name("does-not-exist"), END, [sensor()]) == {**QUIET, "paused": True}
        assert not list(db.parent.glob("*.corrupt-*"))


def test_connector_incomplete_recovers_and_transient_failures_are_quiet(db):
    last = {"at_ms": END - 1, "ok": False, "consecutive_failures": 1}
    plugins = [{"source_namespace": "private.fixture", "enabled": True, "last_run": last}]
    assert summary(db, END, plugins) == QUIET
    last["consecutive_failures"] = 2
    assert summary(db, END, plugins) == {**QUIET, "review": 1}
    assert summary(db, END, [{**plugins[0], "enabled": False}]) == QUIET
    assert summary(db, END, [{**plugins[0], "installed_at_ms": END}]) == QUIET
    assert summary(db, END + 2 * DAY, plugins) == {**QUIET, "as_of_ms": END + 2 * DAY}
    last["ok"] = True
    assert summary(db, END, plugins) == QUIET
    last["capture_health"] = {"first_incomplete_ms": END - 50}
    assert summary(db, END, plugins) == {**QUIET, "review": 1}
    last["capture_health"]["last_complete_ms"] = END - 2
    assert summary(db, END, plugins) == QUIET


def test_owner_only_route_ignores_audit_and_fails_closed(tmp_path, monkeypatch):
    from context_eval import workbench_capture_health

    app = create_workbench_app(tmp_path, enable_plugin_scheduler=False)
    monkeypatch.setattr(workbench_capture_health, "snapshot", lambda *_: pytest.fail("heavy check"))
    with TestClient(app, base_url="http://127.0.0.1:19543") as client:
        assert client.get(ENDPOINT).status_code == 403
        client.headers.update({"X-Raw-Memory-Workbench": "todos"})
        for headers in [
            {"Origin": "null"},
            {"Sec-Fetch-Site": "cross-site"},
            {"Authorization": "Bearer example"},
        ]:
            assert client.get(ENDPOINT, headers=headers).status_code == 403
        assert client.get(ENDPOINT + "?days=30").status_code == 422
        resp = client.get(ENDPOINT)
        assert resp.status_code == 200 and "no-store" in resp.headers["cache-control"]
        assert resp.json() == {**QUIET, "as_of_ms": resp.json()["as_of_ms"]}

        def broken(*args, **kwargs):
            raise ValueError("sensitive detail")

        monkeypatch.setattr(PluginManager, "list_capture_sources", broken)
        for _ in range(2):
            resp = client.get(ENDPOINT)
            assert resp.status_code == 503 and "sensitive" not in resp.text
        (tmp_path / "privacy_pause.json").write_text('{"paused":true}')
        assert client.get(ENDPOINT).json()["paused"] is True


def _run_ui_script(code: str) -> None:
    # CI installs jsdom with the browser extension, outside the repository root's module path.
    subprocess.run(
        ["node", "-e", code, str(_ASSETS_DIR)],
        cwd=Path(__file__).resolve().parents[1] / "extensions/browser",
        check=True,
        timeout=15,
    )


def test_alert_ui_hides_aborts_rechecks_and_handles_stale_responses():
    code = r"""
const {JSDOM}=require("jsdom"), assert=require("node:assert/strict"), fs=require("node:fs");
const dom=new JSDOM('<button id="captureAlert" hidden></button>', {
 url:"http://127.0.0.1:19543/",runScripts:"outside-only",pretendToBeVisual:true});
const w=dom.window,d=w.document,button=d.querySelector("button"),calls=[];
let opening=0, focused=false;
d.hasFocus=()=>focused;
w.openCaptureHealth=()=>opening++;
w.fetchJsonChecked=(path,opts)=>new Promise((resolve,reject)=>calls.push({path,opts,resolve,reject}));
w.eval(fs.readFileSync(process.argv[1]+"/capture_alerts.js","utf8"));
const change=(hidden)=>{
  Object.defineProperty(d,"hidden",{value:hidden,configurable:true});
  d.dispatchEvent(new w.Event("visibilitychange"));
};
const next=()=>new Promise(resolve=>setImmediate(resolve));
const data={blocked:2,setup:1,review:0,paused:false,as_of_ms:Date.now()};
(async()=>{
  change(false); assert.equal(calls.length,0);
  focused=true; w.dispatchEvent(new w.Event("focus")); change(false);
  assert.equal(calls.length,1);
  assert.equal(calls[0].path,"/api/todos/sources/alerts");
  assert.equal(calls[0].opts.headers["X-Raw-Memory-Workbench"],"todos");
  assert.equal(calls[0].opts.maxRetries,0);
  change(true); assert.ok(calls[0].opts.signal.aborted);
  change(false); calls[1].resolve(data); await next();
  assert.match(button.textContent,/2 项受阻/);
  button.click(); assert.equal(opening,1);
  calls[0].resolve({...data,paused:true});await next();
  assert.equal(button.hidden,false);
  d.dispatchEvent(new w.Event("capture-health-refreshed"));
  calls[2].resolve({...data,blocked:0});await next();
  assert.match(button.textContent,/可配对/);
  assert.equal(button.dataset.tone,"info");
  change(true); assert.equal(button.hidden,true);
  change(false);calls[3].resolve({...data,as_of_ms:Date.now()-130000});await next();
  assert.match(button.textContent,/无法检查/);
  change(true);change(false);calls[4].resolve({...data,blocked:0,setup:0});await next();
  assert.equal(button.hidden,true);
  change(true);change(false);calls[5].resolve({...data,paused:true});await next();
  assert.equal(button.hidden,true);
  w.dispatchEvent(new w.Event("pagehide"));
})().catch(e=>{console.error(e);process.exitCode=1}).finally(()=>w.close());
"""
    _run_ui_script(code)


def test_today_uses_one_capture_headline_and_keeps_independent_actions():
    code = r"""
const {JSDOM}=require("jsdom"), assert=require("node:assert/strict"), fs=require("node:fs");
const read=name=>fs.readFileSync(process.argv[1]+"/"+name,"utf8");
const dom=new JSDOM(`<style>${read("workbench.css")}</style>
  <aside class="sidebar"><button id="captureAlert" hidden></button></aside>
  <main class="app-main"><div id="hb-rail-host"></div></main>`,
  {url:"http://127.0.0.1:19543/",runScripts:"outside-only",pretendToBeVisual:true});
const w=dom.window,d=w.document,get=sel=>d.querySelector(sel);
w.esc=String;
w.fmtNum=String;
w.STATE={vault:{pending_requests_count:1},channels:{doctors:{window:{accessibility_trusted:false}}}};
w.eval(read("today.js")+`
  window.draw=(failures,paused=false)=>{
    _resolveConnectTopologyModel=()=>({sourcePills:[],connectedNames:[],activeSourceCount:3,localPaused:paused});
    CONTEXT_HEALTH_STATE.data={failing_plugins:failures,alerts:[
      {id:"privacy:integrity",dimension:"privacy_integrity",severity:"error",title:"检查可见范围"},
    ]};
    renderTodayRailSlot();
  };`);
const tag=()=>w.getComputedStyle(get(".hb-status-tag")).display!=="none";
const button=get("#captureAlert");
const next=()=>new Promise(resolve=>setImmediate(resolve));
d.hasFocus=()=>true;
let result;
w.fetchJsonChecked=async()=>result;
w.eval(read("capture_alerts.js"));
async function update(fields){
  result={as_of_ms:Date.now(),paused:false,blocked:0,review:0,setup:0,...fields};
  d.dispatchEvent(new w.Event("capture-health-refreshed"));
  await next();
}
(async()=>{
  w.draw(2);
  assert.ok(tag());
  const details=get(".hb-sync-details");
  assert.ok(!details.open);
  assert.ok(details.querySelector('[data-rail-item="sources-error"][data-tab="plugins"]'));
  assert.ok(details.querySelector('[data-rail-item="sources-permission"][data-tab="warehouse"]'));
  await update({blocked:2});
  assert.match(button.textContent,/2 项受阻/);
  assert.ok(!tag());
  assert.ok(!get('[data-rail-item="vault-pending"]').closest("details"));
  assert.ok(!get('[data-rail-item="health-privacy:integrity"]').closest("details"));
  details.querySelector("summary").click();
  w.draw(1);
  assert.ok(get(".hb-sync-details").open);
  get(".hb-sync-details summary").click();
  assert.ok(!tag());
  get(".sidebar").hidden=true;
  assert.ok(tag());
  get(".sidebar").hidden=false;
  await update({setup:1});
  assert.ok(tag());
  await update({review:1});
  assert.ok(!tag());
  w.draw(1,true);
  assert.ok(tag() && get(".hb-status-tag.is-paused"));
  w.STATE.channels.doctors={};
  w.draw(0);
  assert.ok(!tag());
  await update({as_of_ms:0});
  assert.ok(!tag());
  w.draw(2);
  assert.ok(tag());
  await update({});
  w.draw(0);
  assert.ok(button.hidden && tag() && !get(".hb-sync-details"));
  assert.equal(get(".hb-status-tag").textContent.trim(),"同步正常");
  assert.ok(!get('[data-rail-item="health-privacy:integrity"]').closest("details"));
})().catch(e=>{console.error(e);process.exitCode=1}).finally(()=>w.close());
"""
    _run_ui_script(code)


def test_history_rendering_protects_source_labels_and_distinguishes_first_denial():
    code = r"""
const fs=require("node:fs"), assert=require("node:assert/strict"), {JSDOM}=require("jsdom");
const esc=s=>String(s).replaceAll("<","&lt;").replaceAll(">","&gt;");
eval(fs.readFileSync(process.argv[1]+"/capture_health.js","utf8"));
const data={as_of_ms:Date.now(),channels:[],writes_48h:0,older_than_30d:0,future:0,
 intervals:[{source:"test",reason:"peer_only",kind:"notification_message",start_ms:500,last_ms:900,count:5},
 {source:"window",reason:"title_denied",kind:"window_focus",start_ms:1000,
 last_ms:4500,first_denied_ms:3000,resumed_ms:5000,count:14}],
 syncs:[{source:"test",enabled:true,ok:true,scan:{first_incomplete_ms:1000}}]};
const html=captureHealthContent(data,"",new Map([["test","<img>"]]),{});
const dom=new JSDOM(html),d=dom.window.document;
assert.equal(d.querySelectorAll(".ch-gap").length,2);
assert.equal(d.querySelectorAll("img").length,0);
assert.match(d.body.textContent,/5 条可见消息/);
assert.match(d.body.textContent,/首次报告未授权/);
assert.match(d.body.textContent,/再次观察到标题/);
assert.match(d.body.textContent,/部分完成/);
dom.window.close();
"""
    _run_ui_script(code)
