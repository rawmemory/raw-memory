"""The capture monitor measures observations, never a guessed completeness rate."""

import json
import sqlite3
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from context_eval.workbench import _ASSETS_DIR, create_workbench_app
from context_eval.workbench_capture_health import DAY, snapshot

END = 1_800_000_000_000
START = END - DAY * 30
ENDPOINT = "/api/todos/sources/health"


def archive(path, samples):
    with sqlite3.connect(path) as conn:
        conn.execute("""CREATE TABLE raw_events(source TEXT, kind TEXT, connector TEXT,
                     t_start INTEGER, created_at INTEGER, deleted INTEGER, event_json TEXT,
                     valid_until INTEGER, id TEXT, device_id TEXT, source_id TEXT)""")
        conn.executemany(
            """INSERT INTO raw_events(source,kind,connector,t_start,created_at,deleted,event_json)
            VALUES(?,?,?,?,?,?,?)""",
            samples,
        )


def event(
    at,
    *,
    source="window",
    kind="window_focus",
    written=None,
    title="",
    deleted=0,
    bad=False,
    connector="private-address",
    trusted=False,
):
    content = {
        "context": {
            "window_title": title,
            "accessibility_trusted": trusted,
            "app_name": "sensitive app",
        }
    }
    return source, kind, connector, at, written or at, deleted, "{" if bad else json.dumps(content)


def test_times_are_distinct_and_payloads_private(tmp_path):
    db = tmp_path / "database?#.sqlite3"
    archive(
        db,
        [
            event(START, title="private document"),
            event(START - 1, written=END - 1),
            event(END + DAY, written=END - 1),
            event(END - 1, written=END),
            event(END - 2, deleted=1),
            event(END - 2 * DAY),
            event(END - 7 * DAY),
            event(END - 1, bad=True),
            event(END - 1, source="ai_chat", kind="chat_turn", connector="chat-history/codex"),
            event(END - 1, source="private-address@example.invalid", kind="arbitrary-private"),
        ],
    )
    before = db.read_bytes()
    result = snapshot(db, END)
    assert db.read_bytes() == before
    assert result["writes_48h"] == 6
    assert (result["older_than_30d"], result["future"]) == (1, 1)
    row, chat, other = result["channels"]
    assert (row["count_48h"], row["count_7d"], row["count_30d"]) == (2, 3, 4)
    assert (row["days"][0], row["days"][-1], len(row["days"])) == (1, 1, 30)
    assert row["title"]["invalid_json"] == 1
    assert row["status"] == "observed"
    assert chat["provider"] == "codex" and other["source"] == other["kind"] == "other"
    assert all(
        word not in json.dumps(result) for word in ["sensitive", "private", "example.invalid"]
    )


def test_title_run_recovery_and_no_baseline(tmp_path):
    for mode in ("gap", "recovered", "none"):
        db = tmp_path / mode
        rows = [event(END - 100 + i, title=" \t", bad=i == 4) for i in range(11)]
        if mode != "none":
            rows.extend([event(END - 104, title="private"), event(END - 104)])
        if mode == "recovered":
            rows.append(event(END - 3, title="available", trusted=True))
        archive(db, rows)
        (row,) = snapshot(db, END)["channels"]
        field = row["title"]
        if mode == "gap":
            assert row["status"] == "title_gap"
            assert field["empty_run"] == 10 and field["first_empty_ms"] == END - 100
            assert field["last_good_ms"] == END - 104 and field["denied_in_run"] == 10
            assert field["last_trusted"] is False
        if mode == "none":
            assert row["status"] == "no_title_baseline"
            assert field["last_good_ms"] is None
        if mode == "recovered":
            assert row["status"] == "observed"
            assert field["empty_run"] == 0 and field["first_empty_ms"] is None


def test_companion_signal_requires_same_source_and_history(tmp_path):
    db = tmp_path / "test"
    events = [
        event(END - i * DAY, source=source, kind="notification_message", written=END - 1)
        for source in ("im.one", "im.two")
        for i in (3, 4, 5)
    ]
    events.extend(
        [
            event(END - 1, source="im.one", kind="visible_message"),
            event(END - 1, source="browser", kind="page_visit"),
            event(END - 3 * DAY, source="browser", kind="page_read"),
        ]
    )
    archive(db, events)
    plugins = [{"source_namespace": src} for src in ("im.one", "im.two")]
    rows = {(r["source"], r["kind"]): r for r in snapshot(db, END, plugins=plugins)["channels"]}
    gap = rows["im.one", "notification_message"]
    assert gap["status"] == "check_gap" and gap["last_event_ms"] == END - 3 * DAY
    assert gap["last_write_ms"] == END - 1
    assert rows["im.two", "notification_message"]["status"] == "quiet"
    assert rows["browser", "page_read"]["status"] == "quiet"


def test_owner_endpoint_and_failure(tmp_path, monkeypatch):
    from context_eval import workbench_capture_health

    base = "http://127.0.0.1:19543"
    app = create_workbench_app(tmp_path, enable_plugin_scheduler=False)
    with TestClient(app, base_url=base) as client:
        assert client.get(ENDPOINT).status_code == 403
        client.headers.update({"X-Raw-Memory-Workbench": "todos"})
        for blocked in [
            {"Authorization": "Bearer dummy"},
            {"Origin": "null"},
            {"Sec-Fetch-Site": "cross-site"},
            {"Origin": "https://bad.invalid"},
        ]:
            assert client.get(ENDPOINT, headers=blocked).status_code == 403
        assert client.get(ENDPOINT + "?path=other").status_code == 422
        response = client.get(ENDPOINT)
        assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
        assert response.json()["capture_windows"] == {}

        def failure(*args):
            raise sqlite3.DatabaseError("private path")

        monkeypatch.setattr(workbench_capture_health, "snapshot", failure)
        for _ in range(2):
            response = client.get(ENDPOINT)
            assert response.status_code == 503 and "private" not in response.text


def test_health_page_on_demand_and_abort():
    code = r"""
const {JSDOM} = require("jsdom");
const fs = require("node:fs");
const assert = require("node:assert/strict");
const dom = new JSDOM('<main id="tab-todos"></main><section id="tab-capture-health"></section>', {runScripts:"outside-only"});
const w = dom.window;
w.esc = (value)=>String(value).replaceAll("<","&lt;").replaceAll(">","&gt;");
w.STATE={warehouse:{sources:[{source:"window",product_name:"<img>"}]}};
w._whSourceLabel=s=>s.product_name;
let calls=0, cancelled=false;
w.fetchJsonChecked=async (path,opts)=>{
  calls++;
  assert.equal(opts.headers["X-Raw-Memory-Workbench"], "todos");
  if(path.includes("/compare")){
    assert.deepEqual(JSON.parse(opts.body),{collector:"ai_chat",provider:"claude"});
    return new Promise((_,reject)=>opts.signal.addEventListener("abort",()=>{
      cancelled=true;reject(new Error("aborted"));
    }));
  }
  assert.equal(path,"/api/todos/sources/health");
  return {as_of_ms:Date.now(),writes_48h:10,older_than_30d:0,future:0,capture_windows:{ai_chat:30},
    channels:[{source:"window",kind:"window_focus",days:Array(30).fill(3),count_48h:6,count_7d:21,count_30d:90,
    status:"title_gap",title:{last_good_ms:1000,first_empty_ms:2000,empty_run:20,present:70},last_event_ms:3000,last_write_ms:4000}]};
};
w.fetch=()=>{};
for(const file of ["todos","capture_health"]) w.eval(fs.readFileSync(process.argv[1]+"/"+file+".js","utf8"));
const tick=()=>new Promise(resolve=>setImmediate(resolve));
(async()=>{
  assert.equal(calls,0);
  w.switchTab = name => {
    if (name==="capture-health") w.mountCaptureHealth();
    else {assert.equal(name,"warehouse");w.unmountCaptureHealth()}
  };
  w.openCaptureHealth();
  w.openCaptureHealth();
  assert.equal(w.document.querySelector("dialog"),null);
  assert.ok(w.document.querySelector("#tab-capture-health .ch-body"));
  await tick();
  const q=s=>w.document.querySelector(s);
  assert.equal(calls,1);
  assert.match(q(".ch-warnings").textContent,/连续 20 条/);
  assert.equal(q(".ch-stream img"),null);
  const focus={source:"window",kind:"window_focus",status:"title_gap",days:[10],
    title:{empty_run:10,latest_permission:false,last_good_ms:1,last_trust_ms:5,first_empty_ms:2}};
  const notif={source:"im.fixture",kind:"notification_message",status:"check_gap",days:[0]};
  const report={channels:[focus,notif],web:[{provider:"example",visits:4,turns:3}],
    recovery:{window:"disabled",web:"paused",notifications:[{source:"im.fixture",state:"no_scope"}]}};
  const panel=()=>{
    const el=w.document.createElement("div");
    el.innerHTML=w.captureHealthContent(report,"",new Map(),{},true);
    return el;
  };
  assert.equal(panel().querySelector(".ch-warnings, [data-recovery], .ch-caution"),null);
  assert.match(panel().textContent,/未见实时采集标记/);
  report.bookmark_devices={checked:3,agree:1,different:1,unverified:1};
  assert.match(panel().textContent,/已入库书签 · 3 条 · 1 条设备字段不一致/);
  assert.match(panel().textContent,/无法核对 1 条/);
  report.bookmark_devices={limit_exceeded:true};
  assert.match(panel().textContent,/未完成设备字段核对/);
  report.recovery.window="enabled";
  report.recovery.web="unpaired";
  assert.ok(panel().querySelector('[data-recovery="accessibility"]'));
  assert.ok(panel().querySelector('[data-recovery="pair"]'));
  focus.title.empty_run=0;
  focus.status="observed";
  assert.equal(panel().querySelector('[data-recovery="accessibility"]'),null);
  assert.equal(w.document.querySelectorAll(".ch-bars i").length,30);
  q("[data-ch=refresh]").click(); await tick();
  assert.equal(calls,2);
  q("#ch-provider").value="claude";
  q("[data-td=compare]").click();await tick();
  assert.equal(calls,3);
  q("[data-ch=close]").click();await tick();
  assert.equal(cancelled,true);
  assert.equal(q(".ch-health"),null);
  assert.equal(q("dialog"),null);
  dom.window.close();
})().catch(e=>{console.error(e);process.exit(1)});
"""
    subprocess.run(
        ["node", "-e", code, str(_ASSETS_DIR)],
        check=True,
        cwd=Path(__file__).resolve().parents[1] / "extensions/browser",
        timeout=20,
    )


def test_web_visits_are_distinct_from_structured_turns(tmp_path):
    db = tmp_path / "web"

    def visit(domain):
        return (
            *event(END - 100, source="browser", kind="page_visit")[:-1],
            json.dumps({"context": {"domain": domain}}),
        )

    archive(
        db,
        [
            visit("chatgpt.com"),
            visit("claude.ai"),
            visit("unrelated.invalid"),
            event(END - 1, source="ai_chat", kind="chat_turn", connector="chat-history/claude-web"),
        ],
    )
    web = snapshot(db, END)["web"]
    assert web == [
        {"provider": "chatgpt", "visits": 1, "turns": 0},
        {"provider": "claude-web", "visits": 1, "turns": 1},
    ]


def test_cancelled_snapshot_does_not_return_partial_totals(tmp_path):
    from threading import Event

    import pytest

    db = tmp_path / "cancel"
    archive(db, [event(END - i) for i in range(1, 2000)])
    stop = Event()
    stop.set()
    with pytest.raises(sqlite3.OperationalError):
        snapshot(db, END, stopped=stop)


def test_denial_and_blank_intervals_are_independent(tmp_path):
    rows = [event(END - 12, title="first", trusted=True)]
    for offset, detail in enumerate(["pending", "title_unavailable", "access_revoked", "unknown"]):
        rows.append(
            (
                *event(END - 10 + offset)[:-1],
                json.dumps({"context": {"window_title_status": detail}}),
            )
        )
    db = tmp_path / "denial"
    archive(db, rows)
    report = snapshot(db, END)["channels"][0]["title"]
    assert report["first_empty_ms"] == END - 10
    assert report["denied_since_ms"] == END - 8
    assert report["latest_permission"] is False and report["last_failure"] is None
    rows.append((*event(END - 1)[:-1], json.dumps({"context": {"window_title": "new"}})))
    archive(tmp_path / "recovered", rows)
    report = snapshot(tmp_path / "recovered", END)["channels"][0]["title"]
    assert report["empty_run"] == 0
    assert report["latest_permission"] is None and report["denied_since_ms"] is None


def test_bookmark_inventory_distinguishes_device_conflicts_without_inference(tmp_path):
    db = tmp_path / "bookmarks"
    archive(db, [])
    old = START - 100 * DAY
    with sqlite3.connect(db) as conn:

        def put(key, device="private-new", *, stamp=old, until=None, deleted=False, **edits):
            doc = {
                "id": key,
                "device_id": "private-new",
                "kind": "bookmark",
                "source": "browser",
                "provenance": {"connector": "private-connector", "source_id": key},
                "t_start": stamp,
                **edits,
            }
            conn.execute(
                "INSERT INTO raw_events VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "browser",
                    "bookmark",
                    "private-connector",
                    stamp,
                    old,
                    deleted,
                    json.dumps(doc) if key != "invalid" else "{",
                    until,
                    key,
                    device,
                    key,
                ),
            )

        put("normal")
        put("old-device", "private-old")
        put("other", "private-old", id="unrelated")
        put("blank", None)
        put("no-dev", device_id="")
        put("invalid")
        put("expired", until=END)
        put("withdrawn", deleted=True)
        put("future", stamp=END)
    before = db.read_bytes()
    stats = snapshot(db, END)
    assert stats["channels"] == []
    assert stats["bookmark_devices"] == {"checked": 6, "agree": 1, "different": 1, "unverified": 4}
    assert "private" not in json.dumps(stats)
    assert before == db.read_bytes()


def test_large_bookmark_inventory_does_not_report_a_partial_match(tmp_path):
    db = tmp_path / "bookmarks"
    archive(db, [])
    with sqlite3.connect(db) as conn:
        conn.executemany(
            """INSERT INTO raw_events (source,kind,deleted,t_start,created_at)
            VALUES ('browser','bookmark',0,1,?)""",
            [(1,)] * 20_001,
        )
    assert snapshot(db, END)["bookmark_devices"] == {"limit_exceeded": True}
