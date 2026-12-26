"""Isolated, one-off chat import without background connectors, real accounts, or personal data."""

import base64
import json
import subprocess
import zipfile
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from context_collectors.chat import (
    parse_chat_export_file,
    parse_pasted_chat_text,
    save_chat_allowlist,
)
from context_eval import workbench_channels_vault as channels
from context_hub import mcp_server
from context_hub.models import PrivacyRuleIn
from context_hub.store import HubStore

ROOT = Path(__file__).resolve().parents[1]
UPLOAD = "/api/channels/chat/upload"
HISTORY = "/api/channels/chat/manual-imports"
PASTE = "/api/channels/chat/paste"


@pytest.fixture
def wb(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("a manual import started an unrelated collector")

    monkeypatch.setattr(channels, "run_collector", forbidden)
    monkeypatch.setattr(channels.ChatInboxCollector, "sync", forbidden)
    root = tmp_path / "synthetic"
    store = HubStore(root)
    app = FastAPI()
    app.include_router(channels.build_channels_and_vault_router(root, store, allow_collector_probes=False))
    try:
        with TestClient(app) as client:
            yield client, store, root
    finally:
        store.close()


def export(count=1):
    return json.dumps({
        "session": {"accountId": "123@chatroom", "name": "示例会话", "isGroup": True},
        "messages": [{"id": f"test-{idx}", "createTime": 1764202000 + idx,
                      "senderName": "示例", "content": f"周三开会，第 {idx} 条"}
                     for idx in range(count)],
    }, ensure_ascii=False)


@pytest.mark.parametrize("encoding", ["utf-8", "gb18030", "utf-16"])
def test_only_selected_bytes_and_manual_import_tag(wb, tmp_path, encoding):
    client, store, root = wb
    inbox = root / "inbox/chat"
    inbox.mkdir(parents=True, exist_ok=True)
    other = inbox / "not-selected.txt"
    other.write_text("Never scan this", encoding="utf-8")
    data = export().encode(encoding)
    selected = tmp_path / "selected.json"
    selected.write_bytes(data)
    expected = parse_chat_export_file(selected, allowlist={"exclude_sessions": []})[0]
    payload = {"filename": selected.name, "content_b64": base64.b64encode(data).decode()}
    res = client.post(UPLOAD, json=payload)
    assert res.status_code == 200, res.text
    assert res.json()["report"]["created"] == 1
    assert "saved_path" not in res.json()
    assert list(inbox.glob("*.txt")) == [other]
    assert not list(inbox.glob("selected*"))
    assert other.read_text() == "Never scan this"
    first = client.get(HISTORY).json()
    assert first["next"] is None and len(first["items"]) == 1
    row = first["items"][0]
    assert "周三开会" in row["preview"]
    record = store.get_raw(row["id"], agent=True)
    assert record["privacy"]["tier"] == "shareable"
    assert record["privacy"]["device_bound"] is True
    assert record["source"] == expected.source
    assert record["provenance"]["source_id"] == expected.provenance.source_id
    assert record["provenance"]["source_hash"] == expected.provenance.source_hash
    assert record["context"]["manual_import"] is True
    assert record["context"]["capture_method"] == "manual_import"
    assert client.post(UPLOAD, json=payload).json()["report"]["existing"] == 1
    assert client.delete(f"/api/channels/source/event/{row['id']}").status_code == 200
    assert client.post(UPLOAD, json=payload).json()["report"]["deleted_skipped"] == 1
    assert not client.get(HISTORY).json()["items"]


def test_manual_import_respects_exclusions_and_preserves_older_restrictions(wb, tmp_path):
    client, store, root = wb
    data = export()
    path = root / "inbox/chat/chat_allowlist.json"
    save_chat_allowlist(path, {"exclude_sessions": ["示例会话"]})
    req = {"filename": "sample.json", "content": data}
    assert client.post(UPLOAD, json=req).status_code == 422
    assert not store.list_raw(agent=False)
    save_chat_allowlist(path, {"exclude_sessions": []})
    source = tmp_path / "original.json"
    source.write_text(data)
    legacy = parse_chat_export_file(source, allowlist={"exclude_sessions": []})[0]
    legacy.privacy.tier = "local_only"
    legacy.privacy.locked = True
    ref = store.ingest_event(legacy)["event"]["id"]
    original = store.get_raw(ref, agent=False)
    assert client.post(UPLOAD, json=req).json()["report"]["existing"] == 1
    assert store.get_raw(ref, agent=False) == original
    assert not store.list_raw(agent=True)
    assert not client.get(HISTORY).json()["items"]


def test_paste_can_correct_timezone_without_duplicate_or_losing_owner_metadata(wb):
    client, store, _ = wb
    content = {"text": "示例 2026/11/27 18:00\n明天同步项目进展", "session_name": "合成"}
    assert client.post(PASTE, json={**content, "source_timezone": "UTC", "project": "retained"}).json()["created"] == 1
    [old] = client.get(HISTORY).json()["items"]
    request = {**content, "source_timezone": "Asia/Shanghai"}
    report = client.post(PASTE, json=request).json()
    assert report["updated"] == 1 and report["created"] == 0
    [new] = client.get(HISTORY).json()["items"]
    assert old["id"] == new["id"] and old["t_start"] - new["t_start"] == 8 * 3_600_000
    assert new["source_time"] == "2026-11-27T18:00:00+08:00"
    assert store.get_raw(old["id"], agent=True)["project"] == "retained"
    assert client.post(PASTE, json={**content, "source_timezone": "UTC+08:00"}).json()["existing"] == 1
    assert client.delete(f"/api/channels/source/event/{old['id']}").status_code == 200
    assert client.post(PASTE, json={**content, "source_timezone": "UTC"}).json()["deleted_skipped"] == 1
    assert not client.get(HISTORY).json()["items"]


def test_retime_cannot_override_earlier_protection_or_accept_bad_zone(wb):
    client, store, _ = wb
    text = "[2026-11-27 18:00] Ada: Example session."
    old, = parse_pasted_chat_text(text, source_timezone="UTC", allowlist={"exclude_sessions": []})
    old.privacy.tier = "local_only"
    old.privacy.locked = True
    ref = store.ingest_event(old)["event"]["id"]
    original = store.get_raw(ref, agent=False)
    blocked = client.post(PASTE, json={"text": text, "source_timezone": "UTC+08:00"})
    assert blocked.json()["existing"] == 1
    assert store.get_raw(ref, agent=False) == original
    assert not store.list_raw(agent=True)
    invalid = client.post(PASTE, json={"text": text, "source_timezone": "Not/Real"})
    assert invalid.status_code == 422 and "时区" in invalid.text and "Not/Real" not in invalid.text
    assert not client.get(HISTORY).json()["items"]


def test_cursor_and_paste_are_reviewable_without_a_plugin(wb):
    client, store, _ = wb
    assert client.post(UPLOAD, json={"filename": "export.json", "content": export(41)}).status_code == 200
    paste = client.post(PASTE, json={"text": "示例 2026/11/27 18:00\n明天同步项目进展", "session_name": "合成"})
    assert paste.status_code == 200 and paste.json()["created"] == 1
    page = client.get(HISTORY).json()
    assert len(page["items"]) == 40
    assert page["items"][0]["session"] == "合成"
    next_page = client.get(HISTORY, params={"before": page["next"]}).json()
    assert len({r["id"] for r in page["items"] + next_page["items"]}) == 42
    assert next_page["next"] is None
    assert client.get(HISTORY, params={"before": -1}).status_code == 422


def test_manual_paste_attributes_evidence_without_rekeying_the_owner_record(wb):
    client, store, _ = wb
    data = {"text": "Ada 2026/11/27 18:00\nPineDock rehearsal at Maple Hall.", "source_timezone": "UTC"}
    legacy, = parse_pasted_chat_text(data["text"], source_timezone="UTC")
    assert client.post(PASTE, json=data).json()["created"] == 1
    [item] = client.get(HISTORY).json()["items"]
    rid = item["id"]
    saved = store.get_raw(rid)
    assert saved["source"] == legacy.source
    assert saved["episode_id"] == legacy.episode_id
    assert saved["provenance"]["source_id"] == legacy.provenance.source_id
    assert saved["provenance"]["connector"] == legacy.provenance.connector
    assert saved["context"]["platform_declared"] is False
    assert store.ingest_event(legacy)["status"] == "existing"
    record = store.expand(rid, level="raw", agent=True)["record"]
    assert record["source"] == "im.chat" and record["context"]["platform"] == "chat"
    assert record["locator"] == record["provenance"]["locator"]
    assert record["locator"].startswith("chat-import://")
    assert record["privacy"]["device_bound"] and record["context"]["manual_import"]
    assert record["content_hash"] == saved["content_hash"]
    assert "wechat" not in json.dumps(record)
    assert store.get_episode(legacy.episode_id, agent=True)["primary_source"] == "im.chat"
    assert store.get_evidence_context_window(rid)["turns"][0]["source"] == "im.chat"
    assert store.query_relations(item_id=rid)["timeline"][0]["source"] == "im.chat"
    for obj in (
        store.get_context_pack(query="PineDock", record_usage=False),
        mcp_server.execute_recall(store, query="PineDock", scope="auto", max_tokens=1600),
    ):
        dumped = json.dumps(obj)
        assert rid in dumped and "im.chat" in dumped and "wechat" not in dumped
    assert store.get_raw(rid) == saved
    store.delete_raw_by_source(legacy.source, legacy.provenance.connector, legacy.provenance.source_id)
    assert client.post(PASTE, json=data).json()["deleted_skipped"] == 1
    assert not store.list_raw(agent=True)


def test_generic_archive_labels_are_per_member_and_do_not_override_known_platforms(wb, tmp_path):
    client, store, _ = wb
    row = {"timestamp": 1791111111111, "id": "123", "sender": "Ada", "text": "PineDock", "session_id": "red"}
    bundle = tmp_path / "mixed.zip"
    with zipfile.ZipFile(bundle, "w") as archive:
        for suffix in ("md", "txt", "html"):
            archive.writestr(f"sample-{suffix}.{suffix}", "Ada 2026/11/27 18:00\nPineDock sample")
        archive.writestr("table.csv", "timestamp,sender,text\n1791111111111,Ada,PineDock")
        archive.writestr("lines.jsonl", json.dumps(row))
        archive.writestr("array.json", json.dumps([{**row, "session_id": "blue"}]))
        for platform in ("", "wechat", "slack"):
            archive.writestr(f"room-{platform}.json", json.dumps({
                "session": {"id": f"room-{platform}", "platform": platform},
                "messages": [{"timestamp": row["timestamp"], "id": "42", "content": "PineDock"}],
            }))
    posted = {"filename": bundle.name, "content_b64": base64.b64encode(bundle.read_bytes()).decode()}
    assert client.post(UPLOAD, json=posted).json()["report"]["created"] == 9
    rows = {r["context"]["import_filename"]: r for r in store.list_raw(agent=True)}
    assert len(rows) == 9
    for platform, source in (("wechat", "wechat"), ("slack", "im.slack")):
        event = rows.pop(f"room-{platform}.json")
        assert event["source"] == source and event["context"]["platform"] == platform
        assert event["provenance"]["source_id"].startswith(f"{platform}:")
        assert event["locator"].startswith(f"{platform}://")
    assert all(e["source"] == "im.chat" and e["context"]["platform"] == "chat" for e in rows.values())
    assert "wechat" not in json.dumps(rows)
    assert client.post(UPLOAD, json=posted).json()["report"]["existing"] == 9


def test_manual_hint_never_overrides_an_explicit_platform_or_another_connector(wb):
    _, store, _ = wb
    event, = parse_pasted_chat_text(
        "Ada 2026/11/27 18:00\nExplicit source", detected_platform="wechat", manual_import=True,
    )
    assert event.provenance.locator.startswith("wechat://") and "platform_declared" not in event.context
    event.provenance.locator = "chat-import://custom"
    event.provenance.connector = "another-importer"
    rid = store.ingest_event(event)["event"]["id"]
    assert store.get_raw(rid, agent=True)["source"] == "wechat"
    assert store.get_episode(event.episode_id, agent=True)["primary_source"] == "wechat"
    assert store.query_relations(item_id=rid)["timeline"][0]["source"] == "wechat"


@pytest.mark.parametrize("notice_first", [True, False])
def test_unattributed_file_keeps_existing_scoped_withdrawal_and_source_policy(wb, tmp_path, notice_first):
    client, store, _ = wb
    base = {"timestamp": 1791111111111, "sender": "Ada", "session_id": "red"}
    message = {**base, "id": "123", "text": "WithdrawnMarker"}
    notice = {**base, "timestamp": base["timestamp"] + 1, "id": "124",
              "text": "<sysmsg><revokemsg><messageId>123</messageId></revokemsg></sysmsg>"}
    legacy = tmp_path / "before.jsonl"
    legacy.write_text(json.dumps(notice if notice_first else message))
    store.ingest_event(parse_chat_export_file(legacy)[0])
    rows = [message if notice_first else notice, {**message, "session_id": "blue", "text": "OtherMarker"}]
    body = {"filename": "after.jsonl", "content": "\n".join(map(json.dumps, rows))}
    assert client.post(UPLOAD, json=body).json()["report"]["created"] == 2
    for _ in range(2):
        assert len(store.list_raw(agent=False, q="WithdrawnMarker")) == 1
        assert not store.list_raw(agent=True, q="WithdrawnMarker")
        assert store.list_raw(agent=True, q="OtherMarker")[0]["source"] == "im.chat"
        assert client.post(UPLOAD, json=body).json()["report"]["existing"] == 2
        store.rebuild_from_l0()
    store.upsert_privacy_rule(PrivacyRuleIn(scope="source", match_value="wechat", default_tier="local_only", priority=1))
    assert client.post(PASTE, json={"text": "Sam 2026/11/27 17:00\nPrivateMarker"}).json()["created"] == 1
    assert len(store.list_raw(agent=False, q="PrivateMarker")) == 1
    assert not store.list_raw(agent=True, q="PrivateMarker")


def test_malformed_input_never_reaches_storage_or_returns_private_text(wb, monkeypatch):
    client, store, _ = wb
    monkeypatch.setattr(channels, "_CHAT_IMPORT_BYTES", 100)
    for body, expected in [
        ({"filename": "../sample.txt", "content": "private"}, 400),
        ({"filename": "sample.sh", "content": "private"}, 400),
        ({"filename": "sample.txt", "content": "", "content_b64": "private"}, 400),
        ({"filename": "sample.json", "content": "private" * 30}, 413),
        ({"filename": "sample.json", "content_b64": "private!"}, 400),
        ({"filename": "sample.zip", "content": "private"}, 422),
    ]:
        response = client.post(UPLOAD, json=body)
        assert response.status_code == expected
        assert "private" not in response.text
    assert not store.list_raw(agent=False)


def test_manual_chat_import_ui_offline(tmp_path):
    assets = ROOT / "packages/eval/src/context_eval/workbench_assets"
    script = r"""
const assert = require("node:assert/strict"), fs = require("node:fs"), vm = require("node:vm");
const {JSDOM} = require("jsdom");
const dom = new JSDOM("<main></main>",{url:"http://127.0.0.1:8765/"});
const document = dom.window.document;
const requests = [];
const env = {document,window:dom.window, STATE:{}, FileReader:dom.window.FileReader, confirm:()=>true,
  fmtNum:String,fmtTimeShort:String, esc:s=>String(s).replaceAll("&","&amp;").replaceAll("<","&lt;"),
  fetch:async(url,opts={})=>{
    requests.push([url,opts.body && JSON.parse(opts.body),opts.method]);
    const data = url.endsWith("/manual-imports")
      ? {items:[{id:"test",actor:"demo",session:"pasted_chat",t_start:1,source_time:"2026-11-27T18:00:00+08:00",
          preview:"<img src=x onerror=alert(1)>"}]}
      : opts.method === "DELETE" ? {deleted_id:"test"}
      : opts.body.includes("content_b64") ? {report:{created:2,existing:1,deleted_skipped:1}} : {created:0,updated:1};
    return {ok:true,json:async()=>data};
  }};
vm.createContext(env);
vm.runInContext(fs.readFileSync(process.argv[1],"utf8"),env);
env.loadWarehouse = async()=>{};
const turn = async()=>new Promise(resolve=>setTimeout(resolve,25));
(async()=>{
  const host=document.querySelector("main");
  host.innerHTML=env._chatImportPanel();
  env._bindChatImport(document.querySelector("#whChatImport"));
  assert.match(host.textContent,/手动连接的本机 Agent/);
  assert.equal(requests.length,0);
  const file=new dom.window.File([new Uint8Array([255,254,1,2])],"example.txt");
  const input=host.querySelector('input[type=file]');
  assert.ok(input.closest(".ch-chat-picker"));
  assert.equal(input.closest(".ch-import-file"),null);
  Object.defineProperty(input,"files",{value:[file]});
  input.form.dispatchEvent(new dom.window.Event("submit",{bubbles:true,cancelable:true}));
  await turn();
  assert.equal(requests[0][1].content_b64,"//4BAg==");
  assert.match(host.querySelector('[role="status"]').textContent,/新增 2 条.*重复 1 条.*跳过已撤回 1 条/);
  host.querySelector('[data-import-view=paste]').click();
  host.querySelector("textarea").value="hello";
  host.querySelector('form[data-import-pane=paste]').requestSubmit();
  await turn();
  assert.deepEqual(requests[1][1],{text:"hello",session_name:null});
  host.querySelector("#whPasteZone").value="UTC+08:00";
  host.querySelector("textarea").value="hello";
  host.querySelector('form[data-import-pane=paste]').requestSubmit();
  await turn();
  assert.equal(requests[2][1].source_timezone,"UTC+08:00");
  assert.match(host.querySelector('[role="status"]').textContent,/更新 1 条/);
  host.querySelector('[data-import-view=history]').click();
  await turn();
  assert.ok(host.querySelector("article") && !host.querySelector("img"));
  assert.ok(host.querySelector("article").textContent.includes("18:00 UTC+08:00"));
  assert.ok(!host.querySelector("article").textContent.includes("pasted_chat"));
  host.querySelector("[data-import-withdraw]").click();
  await turn();
  assert.equal(requests.at(-1)[2],"DELETE");
  assert.equal(host.querySelector("article"),null);
  assert.ok(requests.every(([url])=>url.startsWith("/api/channels/")));
  dom.window.close();
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
    subprocess.run(
        ["node", "-e", script, str(assets / "channels.js")],
        cwd=ROOT / "extensions/browser", check=True, timeout=30,
    )
