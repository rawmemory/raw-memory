"""The owner may compare current sources from a trusted local dashboard, never a demo."""

import runpy
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from context_collectors import capture_audit
from context_hub.store import HubStore

TRIAL = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/try_work_inventory.py"))
BASE = "http://127.0.0.1:19872"
ACCESS = {"Origin": BASE, "X-Raw-Memory-Workbench": "todos"}
ENDPOINT = "/api/todos/sources/compare"
WINDOWS = {"browser": 7, "ai_chat": 30, "voice": 90, "clipboard": 90}


def counts(n):
    return {"eligible": n, "matched": n, "deleted": 0, "time_only": 0, "unmatched": 0}


def example(source):
    return {
        "collector": source,
        "status": "partial",
        "through_ms": 10000,
        "counts": counts(2),
        "sources": {"compared": 1, "untracked": 1},
        "by_kind": {"page_visit": counts(2), "search_query": counts(0)},
    }


@pytest.fixture
def personal(tmp_path, monkeypatch):
    root = tmp_path / "source"
    HubStore(root).close()
    monkeypatch.setenv("CONTEXT_HUB_DATA_DIR", str(root))
    app = TRIAL["create_trial"](tmp_path / "scratch", "fixture", root)
    try:
        with TestClient(
            app, base_url=BASE, headers={**ACCESS, "X-Local-Trial": "fixture"}
        ) as client:
            yield client, root
    finally:
        app.state.board.hub.close()


def test_owner_only_and_fixed_scope(personal, monkeypatch):
    client, root = personal
    calls = []

    def compare(path, source, *, days, settle_minutes):
        calls.append((path, source, days, settle_minutes))
        return example(source)

    monkeypatch.setattr(capture_audit, "compare_capture", compare)
    assert client.get("/api/todos/coverage").json()["capture_windows"] == WINDOWS
    body = {"collector": "browser"}
    for header in (
        {"Origin": "https://example.invalid"},
        {"X-Local-Trial": "other"},
        {"X-Raw-Memory-Workbench": "unknown"},
        {"Authorization": "Bearer fixture"},
        {"sec-fetch-site": "cross-site"},
        {"Content-Type": "application/xml"},
    ):
        assert client.post(ENDPOINT, headers=header, json=body).status_code == 403
    assert (
        client.post(
            ENDPOINT,
            headers={"Content-Type": "text/plain"},
            json=body,
        ).status_code
        == 415
    )
    assert client.get(ENDPOINT).status_code == 405
    for invalid in (
        {},
        {"collector": "all"},
        {"collector": 1},
        {**body, "path": "other"},
        {**body, "days": 1},
    ):
        assert client.post(ENDPOINT, json=invalid).status_code == 422
    assert not calls
    for name in WINDOWS:
        res = client.post(ENDPOINT, json={"collector": name})
        assert res.is_success and res.headers["Cache-Control"] == "no-store"
        report = res.json()
        assert report["status"] == "partial" and report["counts"] == counts(2)
        assert report["sources"]["untracked"] == 1
        assert ("by_kind" in report) == (name == "browser")
    assert calls == [(root, name, days, 10) for name, days in WINDOWS.items()]


def test_no_local_discovery_from_a_demo_or_unrelated_archive(personal, monkeypatch, tmp_path):
    def trap(*args, **kwargs):
        pytest.fail("Unexpected source scan")

    monkeypatch.setattr(capture_audit, "compare_capture", trap)
    client, _ = personal
    demo = tmp_path / "sample"
    monkeypatch.setenv("CONTEXT_HUB_DATA_DIR", str(demo))
    app = TRIAL["create_trial"](demo, "fixture")
    try:
        with TestClient(app, base_url=BASE, headers={**ACCESS, "X-Local-Trial": "fixture"}) as fake:
            for caller in (fake, client):
                assert not caller.get("/api/todos/coverage").json()["capture_windows"]
                assert caller.post(ENDPOINT, json={"collector": "voice"}).status_code == 403
    finally:
        app.state.board.hub.close()


def test_owner_disconnect_stops_the_reader_before_unlocking(personal, monkeypatch):
    import asyncio
    import threading

    client, root = personal
    started = threading.Event()
    stopped = threading.Event()

    def scan(*args, **kwargs):
        started.set()
        for _ in range(350):
            try:
                capture_audit._check(root, "browser")
            except capture_audit._Blocked:
                stopped.set()
                return {"status": "disabled_or_paused"}
            stopped.wait(0.01)
        return example("browser")

    async def request():
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "method": "POST",
            "path": ENDPOINT, "scheme": "http", "query_string": b"",
            "server": ("127.0.0.1", 19872), "client": ("127.0.0.1", 12345),
            "headers": [
                (b"host", b"127.0.0.1:19872"), (b"origin", BASE.encode()),
                (b"x-raw-memory-workbench", b"todos"), (b"x-local-trial", b"fixture"),
                (b"content-type", b"application/json"),
            ],
        }
        submitted = False

        async def receive():
            nonlocal submitted
            if not submitted:
                submitted = True
                return {"type": "http.request", "body": b'{"collector":"browser"}'}
            assert await asyncio.to_thread(started.wait, 5)
            return {"type": "http.disconnect"}

        async def send(message):
            assert b"counts" not in message.get("body", b"")

        await asyncio.wait_for(client.app(scope, receive, send), 8)

    monkeypatch.setattr(capture_audit, "compare_capture", scan)
    asyncio.run(request())
    assert stopped.wait(0.5)
    # No leaked cancellation or lock on a fresh request.
    monkeypatch.setattr(capture_audit, "compare_capture", lambda *a, **kw: example("browser"))
    response = client.post(ENDPOINT, json={"collector": "browser"})
    assert response.is_success and response.json()["counts"] == counts(2)


def test_search_origin_totals_match_and_exclude_raw_terms(personal, monkeypatch):
    client, _ = personal
    obj = example("browser")
    obj["by_kind"] = {"page_visit": counts(0), "search_query": counts(2)}
    parts = {"url": counts(1), "content_annotations": counts(0), "keyword_search_terms": counts(1)}
    obj["by_search_source"] = parts
    parts["url"]["keyword"] = "untrusted"
    parts["unexpected"] = "untrusted"
    monkeypatch.setattr(capture_audit, "compare_capture", lambda *a, **kw: obj)
    response = client.post(ENDPOINT, json={"collector": "browser"})
    assert "untrusted" not in response.text
    assert response.json()["by_search_source"]["url"] == counts(1)
    for invalid in (counts(3), counts(True), {"eligible": 1}):
        parts["url"] = invalid
        assert client.post(ENDPOINT, json={"collector": "browser"}).json() == {"status": "comparison_failed"}


def test_browser_hints_must_partition_outstanding_evidence_and_drop_private_values(personal, monkeypatch):
    client, _ = personal
    obj = example("browser")
    obj["counts"].update(matched=0, time_only=1, unmatched=1)
    obj["by_kind"]["page_visit"] = dict(counts(1), matched=0, unmatched=1)
    obj["by_kind"]["search_query"] = dict(counts(1), matched=0, time_only=1)
    page = dict(possible_short_revisit=1, changed_route=0, unverified=0)
    search = dict(legacy_day_with_page=0, changed_search_source=1, changed_term_or_route=0, unverified=0)
    hints = obj["gap_hints"] = {"page_visit": page, "search_query": search, "debug": "never-forward"}
    page["identity"] = "never-forward"
    monkeypatch.setattr(capture_audit, "compare_capture", lambda *a, **kw: obj)
    response = client.post(ENDPOINT, json={"collector": "browser"})
    assert "never-forward" not in response.text
    assert response.json()["gap_hints"]["search_query"] == search
    for bad in (True, -1, 0, 2, "1"):
        search["changed_search_source"] = bad
        assert client.post(ENDPOINT, json={"collector": "browser"}).json() == {"status": "comparison_failed"}
    search["changed_search_source"] = 1
    del hints["page_visit"]["unverified"]
    assert client.post(ENDPOINT, json={"collector": "browser"}).json() == {"status": "comparison_failed"}


def test_fixed_projection_and_shared_lock(personal, monkeypatch):
    client, _ = personal
    obj = example("browser")
    for d in [obj, obj["counts"], obj["sources"], obj["by_kind"], obj["by_kind"]["page_visit"]]:
        d["arbitrary"] = "untrusted"
    body = {"collector": "browser"}

    def slow(*args, **kwargs):
        assert client.post("/api/todos/sources/audit", json={}).status_code == 409
        assert client.post(ENDPOINT, json=body).status_code == 409
        return obj

    monkeypatch.setattr(capture_audit, "compare_capture", slow)
    res = client.post(ENDPOINT, json=body)
    assert res.is_success and "arbitrary" not in res.text and "untrusted" not in res.text
    assert res.json()["by_kind"]["page_visit"] == counts(2)

    def fail(*args, **kwargs):
        raise OSError("untrusted")

    monkeypatch.setattr(capture_audit, "compare_capture", fail)
    assert client.post(ENDPOINT, json=body).json() == {"status": "comparison_failed"}
    monkeypatch.setattr(capture_audit, "compare_capture", lambda *a, **kw: obj)
    for bad in (True, -1, 3, "untrusted", 2**60):
        obj["counts"]["unmatched"] = bad
        assert client.post(ENDPOINT, json=body).json() == {"status": "comparison_failed"}
    obj["status"] = "disabled_or_paused"
    assert client.post(ENDPOINT, json=body).json() == {"status": "disabled_or_paused"}
    obj["status"] = "untrusted"
    assert client.post(ENDPOINT, json=body).json() == {"status": "comparison_failed"}


def test_owner_capture_gates_live_workbench(tmp_path, monkeypatch):
    from context_eval.workbench import create_workbench_app

    root = tmp_path / "personal"
    monkeypatch.setenv("CONTEXT_HUB_DATA_DIR", str(root))
    app = create_workbench_app(root, enable_plugin_scheduler=False)
    body = {"collector": "voice"}
    with TestClient(app, base_url=BASE) as client:
        assert client.post(ENDPOINT, json=body).status_code == 403
        client.headers.update(ACCESS)
        assert client.get("/api/todos/coverage").json()["capture_windows"] == WINDOWS
        called = []

        def check(*args, **kwargs):
            called.append(args)
            return {
                "collector": "voice",
                "status": "no_comparable_source",
                "sources": {"compared": 0, "untracked": 1},
            }

        monkeypatch.setattr(capture_audit, "compare_capture", check)
        for headers in (
            {"Origin": "chrome-extension://" + "a" * 32},
            {"Origin": "null"},
            {"Host": "invalid.example"},
        ):
            assert client.post(ENDPOINT, headers=headers, json=body).status_code in (400, 403)
        assert not called
        res = client.post(ENDPOINT, json=body)
        assert res.is_success
        assert res.json()["status"] == "no_comparable_source" and "counts" not in res.json()
        assert called == [(root, "voice")]


def test_coverage_uses_reviewed_calendar_names_only_for_exact_visible_pairs(personal):
    from contextlib import closing

    from context_eval.bundled_connectors import list_bundled
    from context_eval.plugin_manager import PluginManager
    from context_hub.models import now_ms

    client, root = personal
    local, other = "calendar.local", "calendar.lark"
    catalog = {v["source_namespace"]: v for v in list_bundled(PluginManager(root))}
    with closing(HubStore(root)) as store:
        for index, (source, connector, tier) in enumerate([
            (local, catalog[local]["id"], "shareable"),
            (other, catalog[other]["id"], "shareable"),
            (other, "manual-import", "shareable"),
            ("calendar.custom", catalog[other]["id"], "shareable"),
            (other, "restricted", "local_only"),
        ]):
            store.ingest_event({
                "source": source, "kind": "task", "t_start": now_ms() - 900_000,
                "actor": "self", "project": "canvas", "privacy": {"tier": tier},
                "content": {"text": f"Untrusted sample {index}"},
                "provenance": {"connector": connector, "source_id": str(index)},
            })
    url = "/api/todos/coverage"
    all_rows = client.get(url).json()["channels"]
    scoped = client.post(url, json={"project": "canvas"}).json()
    assert "capture_windows" not in scoped
    assert len(all_rows) == 5 and len(scoped["channels"]) == 4
    assert next(r for r in all_rows if r["connector"] == "restricted")["withheld"] == 1
    for rows in (all_rows, scoped["channels"]):
        assert sum(r["available"] for r in rows) == 4
        assert {r["source"]: r["source_label"] for r in rows if "source_label" in r} == {
            name: catalog[name]["name"] for name in (local, other)
        }
        assert all("source_label" not in r for r in rows
                   if r["connector"] == "manual-import" or r["source"] == "calendar.custom")
    assert client.post(ENDPOINT, json={"collector": "plugins"}).status_code == 422


def test_comparison_is_explicit_and_late_results_do_not_reopen(personal):
    import json
    import subprocess

    client, _ = personal
    f = {
        name: client.get("/api/todos" + path).json()
        for name, path in (
            ("list", "?history=true"),
            ("coverage", "/coverage"),
            ("batches", "/batches?limit=6"),
        )
    }
    f.update(html=client.get("/").text, script=client.get("/trial.js").text)
    script = r"""
const assert=require('node:assert/strict');
const f=JSON.parse(require("node:fs").readFileSync(0,"utf8"));
const w=new (require("jsdom").JSDOM)(f.html,{runScripts:"outside-only"}).window;
let request=[];
w.fetch=async(path,opts)=>{
  if(path.endsWith('/sources/compare')) return new Promise(resolve=>{
    assert.equal(opts.method,'POST');
    assert.equal(opts.headers['X-Raw-Memory-Workbench'],'todos');
    request.push({body:JSON.parse(opts.body),signal:opts.signal,send:value=>resolve({ok:true,json:async()=>value})});
  });
  const value=path.includes("batches")?f.batches:path.endsWith("/coverage")?f.coverage:f.list;
  return {ok:true,json:async()=>value};
};
const find=s=>w.document.querySelector(s);
const click=k=>find('[data-td="'+k+'"]').click();
const prompt=()=>find("dialog").textContent;
const next=()=>new Promise(resolve=>setImmediate(resolve));
(async()=>{
  w.eval(f.script); await next();
  const sampleChannel={available:1,withheld:0,days_utc:[],unobserved_days_utc:[]};
  f.coverage.channels.push(
    {...sampleChannel,source:"calendar.local",source_label:"Local calendar",connector:"calendar-one"},
    {...sampleChannel,source:"calendar.second",source_label:"Other calendar",connector:"calendar-two"},
    {...sampleChannel,source:"calendar.unknown",connector:"other <b>import</b>"});
  click("coverage"); await next();
  assert.equal(request.length,0);
  const rows=[...w.document.querySelectorAll('dialog details.td-coverage')];
  assert.equal(rows.length,3);
  assert.match(rows[0].querySelector("summary").textContent,/Local calendar · calendar\.local/);
  assert.match(rows[1].querySelector("summary").textContent,/Other calendar · calendar\.second/);
  assert.match(rows[1].textContent,/calendar-two/);
  assert.match(rows[2].textContent,/calendar\.unknown · other <b>import<\/b>/);
  assert.equal(rows[2].querySelector('b'),null);
  const select=k=>find('[data-td="compare"][data-collector="'+k+'"]').click();
  assert.equal(w.document.querySelectorAll('[data-td="compare"]').length,4);
  select('browser'); await next();
  assert.deepEqual(request[0].body,{collector:'browser'});
  assert.match(prompt(),/停止核对/);
  assert.equal(request[0].signal.aborted,false);
  click('close'); await next();
  assert.equal(request[0].signal.aborted,true);
  const sample={status:'partial',through_ms:1700000000000,counts:{eligible:16,matched:8,unmatched:6,time_only:1,deleted:1},
    sources:{compared:1,profiles:2,untracked:1,distinct_visits:12,any_matched_visits:7,fully_matched_visits:5},
    by_kind:{page_visit:{matched:7,eligible:11},search_query:{matched:1,eligible:5}},
    gap_hints:{page_visit:{possible_short_revisit:2,unverified:1},
      search_query:{legacy_day_with_page:3,changed_search_source:1,private:"untrusted-label"}},
    by_search_source:{url:{matched:1,eligible:2},content_annotations:{matched:0,eligible:0},
      keyword_search_terms:{matched:0,eligible:3}}};
  request[0].send(sample); await next();
  assert(!find("dialog").open);
  click('coverage'); await next(); select('browser'); await next();
  request[1].send(sample); await next();
  assert.match(prompt(),/搜索.*1\s*\/\s*5/);
  assert.match(prompt(),/仅时间相近.*1|1.*仅时间相近/);
  assert.match(prompt(),/已撤回.*1|1.*已撤回/);
  assert.match(prompt(),/5 次.*齐全/);
  assert.match(prompt(),/网址中的搜索词.*1\s*\/\s*2/);
  assert.match(prompt(),/网址关联词.*0\s*\/\s*3/);
  assert.match(prompt(),/不代表.*主动搜索/);
  assert.match(prompt(),/复访.*2 条/);
  assert.match(prompt(),/同日同词记录.*3 条/);
  assert.match(prompt(),/搜索词来源变化.*1 条/);
  assert.match(prompt(),/不会自动补录/);
  assert.doesNotMatch(prompt(),/untrusted-label/);
  assert.doesNotMatch(prompt(),/访问标注词/);
  find('dialog [data-td="coverage"]').click(); await next();
  select('clipboard');await next();
  request[2].send({status:'no_comparable_source',sources:{compared:0,untracked:1}}); await next();
  assert.match(prompt(),/没有可核对/);assert.doesNotMatch(prompt(),/100%|0\s*\/\s*0/);
  find('dialog [data-td="coverage"]').click(); await next();select('voice');await next();
  request[3].send({status:'disabled_or_paused',counts:{matched:999},sources:{compared:999}});
  await next();assert.match(prompt(),/暂停/);assert.doesNotMatch(prompt(),/999/);
  find('dialog [data-td="coverage"]').click(); await next();
  const providers=find('#td-compare-provider');
  assert.equal(providers.value,'codex');
  assert.equal(providers.options.length,10);
  assert.equal([...providers.options].find(o=>o.value==='antigravity_cli').textContent,'Antigravity CLI');
  providers.value='antigravity';
  providers.dispatchEvent(new w.Event('change',{bubbles:true})); await next();
  assert.equal(request.length,4);
  select('ai_chat'); await next();
  assert.deepEqual(request[4].body,{collector:'ai_chat',provider:'antigravity'});
  request[4].send({...sample,sources:{compared:2,body_matched:5,role_matched:8,time_matched:6,
    fully_matched:4,order_matched:6,order_compared:7,indexed_only_turns:3,indexed_only_other:3}});
  await next();assert.match(prompt(),/Antigravity/);
  assert.match(prompt(),/正文、时间和角色均一致4\s*\/\s*8/);
  assert.match(prompt(),/原始顺序一致6\s*\/\s*7/);
  assert.match(prompt(),/仅在索引中找到3 条/);
  assert.match(prompt(),/未计入.*不能据此判断.*丢失/);
  find('dialog [data-td="coverage"]').click(); await next();
  assert.equal(find('#td-compare-provider').value,'antigravity');
  find('#td-compare-provider').value='cursor';
  select('ai_chat');await next();
  request[5].send({status:'partial',through_ms:1700000000000,
    counts:{matched:0,eligible:0,unmatched:0,time_only:0,deleted:0},sources:{compared:1,pending_bodies:12}});
  await next();assert.match(prompt(),/没有可比对话/);
  assert.match(prompt(),/正文待确认 12/);assert.doesNotMatch(prompt(),/已匹配|未匹配|100%|0\s*\/\s*0/);
  find('dialog [data-td="coverage"]').click();await next();select('voice');await next();
  const receipts={checked:8,matched:4,eligible:5,unmatched:1,no_transcript:3};
  request[6].send({status:'no_comparable_source',sources:{missing_inbox:1},cloud_receipts:receipts});
  await next();assert.match(prompt(),/未找到.*收件箱/);
  assert.match(prompt(),/云盘.*历史回执/);assert.match(prompt(),/4\s*\/\s*5/);
  assert.match(prompt(),/不能相加/);assert.doesNotMatch(prompt(),/100%|0\s*\/\s*0/);
  find('dialog [data-td="coverage"]').click();await next();select('voice');await next();
  request[7].send({status:'partial',counts:{matched:2,eligible:3,unmatched:1,time_only:0,deleted:0},
    through_ms:1700000000000,sources:{compared:6},cloud_receipts:receipts});
  await next();assert.match(prompt(),/2\s*\/\s*3/);assert.match(prompt(),/4\s*\/\s*5/);
  assert.doesNotMatch(prompt(),/6\s*\/\s*8/);
  find('dialog [data-td="coverage"]').click(); await next();select('ai_chat');await next();
  request.at(-1).send({status:'no_comparable_source',sources:{compared:0,pending_or_changed:1,
    indexed_only_turns:2,indexed_only_pending_session:2}});
  await next();assert.match(prompt(),/同步完成后重试/);assert.match(prompt(),/索引中有 2 条消息暂时无法核对/);
  assert.doesNotMatch(prompt(),/已匹配|100%|0\s*\/\s*0/);
  find('dialog [data-td="coverage"]').click(); await next();select('browser');await next();
  const delayed=request.at(-1);
  assert.equal(delayed.signal.aborted,false);
  find('dialog [data-td="coverage"]').click();await next();
  assert.equal(delayed.signal.aborted,true);
  delayed.send(sample);await next();
  assert(find('#td-compare-provider'));
  select('browser');await next();
  const hidden=request.at(-1);
  w.closeWorkInventory();
  assert.equal(hidden.signal.aborted,true);
  hidden.send(sample);await next();
  assert(!find('dialog'));
  await w.openWorkInventory();await next();click('coverage');await next();
  click('close'); f.coverage.capture_windows={};await next();click('coverage');await next();
  assert(!find('[data-td="compare"]'));
  w.close();
})().catch(err=>{console.error(err);process.exit(1);});
"""
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        ["node", "-e", script],
        check=True,
        timeout=20,
        cwd=root / "extensions" / "browser",
        input=json.dumps(f),
        text=True,
    )


def test_paused_and_symlinked_roots_do_not_discover_sources(personal, monkeypatch, tmp_path):
    client, root = personal
    body = {"collector": "ai_chat"}

    def stop(*args, **kwargs):
        pytest.fail("Paused comparison must not enumerate local sessions")

    monkeypatch.setattr(capture_audit.AIChatCollector, "_scan_codex_entries", stop)
    (root / "privacy_pause.json").write_text('{"paused":true}')
    assert client.post(ENDPOINT, json=body).json() == {"status": "disabled_or_paused"}
    pointer = tmp_path / "pointer"
    pointer.symlink_to(root, target_is_directory=True)
    monkeypatch.setenv("CONTEXT_HUB_DATA_DIR", str(pointer))
    assert client.post(ENDPOINT, json=body).status_code == 403
    other = TRIAL["create_trial"](tmp_path / "other", "fixture", pointer)
    try:
        with TestClient(
            other, base_url=BASE, headers={**ACCESS, "X-Local-Trial": "fixture"}
        ) as alt:
            assert alt.post(ENDPOINT, json=body).status_code == 403
    finally:
        other.state.board.hub.close()


def test_real_collector_compares_tracked_synthetic_conversation_in_preview(
    personal, monkeypatch, tmp_path
):
    import json
    import time
    from datetime import UTC, datetime

    from context_collectors.ai_chat import AIChatCollector

    client, root = personal
    f = tmp_path / "rollout-fixture.jsonl"
    stamp = datetime.fromtimestamp(time.time() - 3600, UTC).isoformat()
    f.write_text(
        "".join(
            json.dumps(obj) + "\n"
            for obj in (
                {"type": "session_meta", "timestamp": stamp, "payload": {"id": "fictional-scan", "source": "cli"}},
                {
                    "type": "event_msg",
                    "timestamp": stamp,
                    "payload": {
                        "type": "item_completed",
                        "thread_id": "fictional-scan",
                        "item": {
                            "id": "m",
                            "type": "UserMessage",
                            "content": [{"type": "text", "text": "not in owner comparison"}],
                        },
                    },
                },
            )
        )
    )
    st = f.stat()
    monkeypatch.setattr(
        AIChatCollector,
        "_scan_codex_entries",
        lambda self: ([(st.st_mtime_ns, st.st_ino, st.st_size, f)], 0, 0),
    )
    check = {"collector": "ai_chat"}
    result = client.post(ENDPOINT, json=check)
    assert result.json()["status"] == "no_comparable_source"
    assert result.json()["sources"]["untracked"] == 1
    current = HubStore(root)
    try:
        current.set_collector_checkpoint(
            "ai_chat",
            f"codex:{f}",
            inode=st.st_ino,
            file_size=st.st_size,
            mtime_ns=st.st_mtime_ns,
            byte_offset=st.st_size,
        )
    finally:
        current.close()
    result = client.post(ENDPOINT, json=check)
    assert result.json()["counts"]["unmatched"] == 1
    assert result.json()["sources"]["owner_unmatched"] == 1
    for secret in ("fictional-scan", "not in owner comparison", "rollout-fixture", str(tmp_path)):
        assert secret not in result.text


def test_one_selected_provider_with_a_closed_aggregate_projection(personal, monkeypatch):
    client, root = personal
    invoked = []

    def compare(path, source, *, days, settle_minutes, provider):
        assert (path, source, days, settle_minutes) == (root, "ai_chat", 30, 10)
        invoked.append(provider)
        answer = example(source)
        answer["provider"] = provider
        answer["sources"].update(
            fully_matched=1, body_matched=1, role_matched=2, time_matched=2, order_matched=1,
            order_compared=1, arbitrary="do not return",
        )
        return answer

    monkeypatch.setattr(capture_audit, "compare_capture", compare)
    for payload in (
        {"collector": "voice", "provider": "claude"},
        {"collector": "ai_chat", "provider": "all"},
        {"collector": "ai_chat", "provider": "unsupported"},
        {"collector": "ai_chat", "provider": None},
        {"collector": "ai_chat", "provider": {"path": "unknown"}},
    ):
        assert client.post(ENDPOINT, json=payload).status_code == 422
    assert not invoked
    request = {"collector": "ai_chat", "provider": "gemini_cli"}
    answer = client.post(ENDPOINT, json=request)
    assert answer.status_code == 200 and invoked == ["gemini_cli"]
    assert answer.json()["sources"]["fully_matched"] == 1
    assert "arbitrary" not in answer.text and "do not return" not in answer.text
    for field, value in (
        ("body_matched", 4), ("role_matched", -1), ("fully_matched", 2),
        ("time_matched", True), ("order_matched", 2),
    ):
        bogus = compare(root, "ai_chat", days=30, settle_minutes=10, provider="gemini_cli")
        bogus["sources"][field] = value
        monkeypatch.setattr(capture_audit, "compare_capture", lambda *a, saved=bogus, **kw: saved)
        assert client.post(ENDPOINT, json=request).json() == {"status": "comparison_failed"}
    bogus["sources"][field] = 1
    bogus["provider"] = "cursor"
    assert client.post(ENDPOINT, json=request).json() == {"status": "comparison_failed"}


def test_index_only_conversation_counts_are_separate_and_checked(personal, monkeypatch):
    client, _ = personal
    obj = example("ai_chat")
    obj.update(status="compared", provider="codex")
    stats = obj["sources"] = dict(
        compared=1, fully_matched=2, body_matched=2, role_matched=2, time_matched=2,
        order_matched=2, order_compared=2, indexed_only_turns=4, indexed_only_unseen_session=1,
        indexed_only_pending_session=1, indexed_only_other=2, indexed_only_enrolled_session=1,
        indexed_only_detail="not for display",
    )
    monkeypatch.setattr(capture_audit, "compare_capture", lambda *a, **kw: obj)
    request = {"collector": "ai_chat"}
    answer = client.post(ENDPOINT, json=request).json()
    assert answer["status"] == "partial" and answer["counts"] == counts(2)
    assert answer["sources"] == {k: v for k, v in stats.items() if k != "indexed_only_detail"}
    for key, value in (
        ("indexed_only_turns", 5), ("indexed_only_enrolled_session", 3),
        ("indexed_only_pending_session", True), ("indexed_only_unseen_session", -1),
    ):
        obj["sources"] = {**stats, key: value}
        assert client.post(ENDPOINT, json=request).json() == {"status": "comparison_failed"}


@pytest.mark.parametrize("status", ["no_comparable_source", "partial"])
def test_local_voice_history_has_its_own_closed_projection(personal, monkeypatch, status):
    client, _ = personal
    obj = example("voice")
    obj["status"] = status
    if status == "no_comparable_source":
        obj["sources"] = {"missing_inbox": 1, "compared": 0}
        del obj["counts"]
    cloud = dict(
        checked=6, duplicate=1, invalid=0, conflicts=0, unknown=0, superseded=0,
        silence=1, no_transcript=1, eligible=3, matched=1, deleted=1, unmatched=1, truncated=0,
    )
    obj["cloud_receipts"] = {**cloud, "path": "untrusted"}
    monkeypatch.setattr(capture_audit, "compare_capture", lambda *a, **kw: obj)
    request = {"collector": "voice"}
    result = client.post(ENDPOINT, json=request)
    assert result.json()["cloud_receipts"] == cloud and "untrusted" not in result.text
    if status == "no_comparable_source":
        assert result.json()["sources"]["missing_inbox"] == 1
    for k, v in (("duplicate", -1), ("eligible", 4), ("truncated", 2),
                 ("matched", 2), ("invalid", "untrusted"), ("checked", True), ("unknown", 100)):
        obj["cloud_receipts"] = {**cloud, k: v}
        assert client.post(ENDPOINT, json=request).json() == {"status": "comparison_failed"}
    obj["cloud_receipts"] = cloud
    obj["status"] = "disabled_or_paused"
    assert client.post(ENDPOINT, json=request).json() == {"status": "disabled_or_paused"}
