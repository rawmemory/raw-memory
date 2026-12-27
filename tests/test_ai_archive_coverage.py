"""Read-only comparison of independently evidenced AI turns with local archive fixtures."""

import io
import json
import os
import subprocess
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from context_collectors.ai_chat.archive import ArchiveError, parse_archive_data
from context_collectors.ai_chat.coverage import archive_coverage, parse_coverage_file
from context_collectors.ai_chat.web_capture import WEB_HOSTS, WebObservation, save_turns, web_events
from context_eval.workbench import _ASSETS_DIR, create_workbench_app
from context_hub.store import HubStore

BASE = "/api/channels/ai_chat/archive"
COMPARE = BASE + "/coverage"
FILE = {"Content-Type": "application/octet-stream"}
SID = "fixture-privately-selected"
SENT = 1_700_000_000_000


def _archive(session=SID):
    def node(key, role, parent=None):
        return {
            "parent": parent,
            "message": {
                "id": key,
                "author": {"role": role},
                "content": {"content_type": "text", "parts": ["Private fixture body " + key]},
                "create_time": SENT / 1000,
            },
        }

    return {
        "conversation_id": session,
        "current_node": "answer",
        "mapping": {
            "prompt": node("prompt", "user"),
            "answer": node("answer", "assistant", "prompt"),
        },
    }


def _capture(store, session=SID, *, native=True, dated=False):
    data = WebObservation(
        provider="chatgpt",
        host="chatgpt.com",
        session=session,
        observed_at=SENT + 100,
        incomplete=False,
        history=True,
        turns=[
            {
                "index": 0,
                "id": "prompt" if native else None,
                "role": "user",
                "text": "Private fixture body prompt",
                "at": SENT if dated else None,
            }
        ],
    )
    return save_turns(store, web_events(data))


@pytest.mark.parametrize("archive_first", [True, False])
def test_web_and_archive_keep_independent_id_and_time_evidence(tmp_path, archive_first):
    store = HubStore(tmp_path)
    result = parse_archive_data([_archive()])
    if archive_first:
        save_turns(store, result.events)
        empty = archive_coverage(store, result)
        assert empty["messages"]["matched"] == empty["sessions"]["web"] == 0
        assert empty["messages"]["stored_archive_only"] == 2
    _capture(store)
    save_turns(store, result.events)
    assert save_turns(store, result.events) == {"existing": 2}
    actual = archive_coverage(store, result)
    assert actual["messages"]["stored_archive_only"] == 1
    assert actual["messages"]["matched"] == actual["messages"]["matched_undated"] == 1
    assert actual["messages"]["body_checked"] == actual["messages"]["order_checked"] == 1
    assert actual["messages"]["verified"] == 0
    assert actual["messages"]["export_undated"] == 0
    assert actual["messages"]["time_checked"] == 0
    assert actual["sessions"]["matched"] == 1
    assert _capture(store, dated=True) == {"updated": 1}
    assert _capture(store) == {"existing": 1}
    assert archive_coverage(store, result)["messages"]["matched_undated"] == 0
    rows = store.list_raw(agent=False)
    assert len(rows) == 2 and all(r["context"]["capture_method"] == "archive" for r in rows)
    assert len(store.list_raw(agent=True)) == 2 and all(r["privacy"]["device_bound"] for r in rows)
    proof = next(r for r in rows if r["context"].get("web_observed"))
    assert proof["context"]["web_message_id"] == "prompt"
    assert proof["context"]["web_timestamp_status"] == "recorded"
    assert proof["context"]["web_timestamp_ms"] == SENT
    before = archive_coverage(store, result)
    assert before["messages"]["time_checked"] == 1
    assert before["messages"]["time_mismatch"] == 0
    assert before["messages"]["verified"] == 1
    assert before["recall"] == {"sessions": 1, "messages": 0.5, "verified": 0.5}
    store.rebuild_from_l0()
    assert archive_coverage(store, result) == before
    store.delete_raw(proof["id"])
    expected = archive_coverage(store, result)
    assert expected["messages"]["withdrawn"] == 1
    assert expected["messages"]["matched"] == 0
    assert expected["messages"]["reference"] == 1
    assert _capture(store) == {"deleted_skipped": 1}
    store.close()
    for suffix in ("", "-wal", "-shm"):
        (tmp_path / f"hub.sqlite3{suffix}").unlink(missing_ok=True)
    store = HubStore(tmp_path)
    store.rebuild_from_l0()
    assert archive_coverage(store, result) == expected
    store.close()


@pytest.mark.parametrize("delta,expected", [(1, 0), (5, 1)])
def test_time_mismatch_survives_archive_reconciliation(tmp_path, delta, expected):
    store = HubStore(tmp_path)
    ref = _archive()
    ref["mapping"]["prompt"]["message"]["create_time"] += delta
    result = parse_archive_data([ref])
    _capture(store, dated=True)
    before = archive_coverage(store, result)
    assert before["messages"]["time_checked"] == 1
    assert before["messages"]["time_mismatch"] == expected
    save_turns(store, result.events)
    assert archive_coverage(store, result)["messages"]["time_mismatch"] == expected
    rows = store.list_raw(agent=False)
    proof = next(r for r in rows if r["context"].get("web_observed"))
    assert proof["t_start"] == SENT + delta * 1000
    assert proof["context"]["web_timestamp_ms"] == SENT
    store.close()


def test_wrong_role_or_provider_cannot_prove_a_match(tmp_path):
    store = HubStore(tmp_path)
    _capture(store, dated=True)
    ref = _archive()
    ref["mapping"]["prompt"]["message"]["author"]["role"] = "assistant"
    other = {
        "uuid": SID,
        "chat_messages": [
            {"uuid": "prompt", "sender": "human", "text": "Private fixture body prompt"}
        ],
    }
    result = parse_archive_data([ref, other])
    report = archive_coverage(store, result)
    assert report["sessions"]["reference"] == 2
    assert report["sessions"]["matched"] == 1
    assert report["messages"]["matched"] == 0
    assert report["messages"]["role_checked"] == report["messages"]["role_mismatch"] == 1
    assert report["by_provider"]["claude-web"]["messages"]["role_checked"] == 0
    assert report["messages"]["time_checked"] == 0
    store.close()


def test_web_coverage_excludes_provisional_ids_and_alternates(tmp_path):
    store = HubStore(tmp_path)
    data = _archive()
    data["mapping"]["old"] = data["mapping"]["answer"] | {
        "message": {**data["mapping"]["answer"]["message"], "id": "old"}
    }
    data["mapping"]["answer"]["message"].pop("create_time")
    result = parse_archive_data([data, data])
    _capture(store, native=False)
    save_turns(store, result.events)
    answer = archive_coverage(store, result)
    assert answer["warnings"]["duplicate_message"] == 3
    assert answer["sessions"]["matched"] == 1
    assert answer["messages"]["matched"] == 0
    assert answer["messages"]["web_without_id"] == 1
    assert answer["messages"]["alternate"] == 1
    assert answer["messages"]["reference"] == 2
    assert answer["messages"]["export_undated"] == 1
    _capture(store, dated=True)
    assert archive_coverage(store, result)["messages"]["matched"] == 1
    store.close()


@pytest.mark.parametrize("zipped", [False, True])
def test_only_owner_can_compare_no_mutation_no_identifiers(tmp_path, zipped):
    client = TestClient(create_workbench_app(tmp_path, enable_plugin_scheduler=False))
    store = HubStore(tmp_path)
    _capture(store)
    _capture(store, session="web-only-session")
    before = store.list_raw(agent=False)
    packet = json.dumps([_archive(), _archive("archive-only-session")]).encode()
    if zipped:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("conversations-001.json", packet)
        packet = buf.getvalue()
    for origin in ("chrome-extension://" + "a" * 32, "https://example.org", "null"):
        assert (
            client.post(COMPARE, headers={**FILE, "Origin": origin}, content=packet).status_code
            == 403
        )
    resp = client.post(COMPARE, headers=FILE, content=packet)
    assert resp.status_code == 200
    assert SID not in resp.text and "fixture body" not in resp.text and "prompt" not in resp.text
    assert resp.json()["sessions"] == dict(reference=2, web=2, matched=1, web_only=1, export_only=1)
    msg = resp.json()["messages"]
    assert (msg["reference"], msg["matched"], msg["web_only"], msg["export_only"]) == (4, 1, 1, 3)
    assert before == store.list_raw(agent=False)
    assert client.post(COMPARE, json=[]).status_code == 415
    err = client.post(COMPARE, headers=FILE, content=b"not-archive-private-fixture")
    assert err.status_code == 422 and "fixture" not in err.text
    assert before == store.list_raw(agent=False)
    store.close()


def test_unverifiable_activity_has_no_false_coverage(tmp_path):
    result = parse_archive_data(
        [{"header": "Gemini", "title": "Prompted Fixture", "time": "2024-02-03T00:00:00Z"}]
    )
    store = HubStore(tmp_path)
    save_turns(store, result.events)
    value = archive_coverage(store, result)
    assert value["messages"]["export_without_id"] == 1
    assert value["messages"]["reference"] == value["sessions"]["reference"] == 0
    assert value["recall"] == {"sessions": None, "messages": None, "verified": 0}
    store.close()


def test_compare_action_jsdom(tmp_path):
    root = Path(__file__).resolve().parents[1]
    modules = root / "extensions/browser/node_modules"
    if not (modules / "jsdom").is_dir():
        common = subprocess.check_output(
            ["git", "rev-parse", "--git-common-dir"], cwd=root, text=True
        ).strip()
        modules = (root / common).resolve().parent / "extensions/browser/node_modules"
    result = parse_archive_data(
        [
            _archive(),
            {"uuid": SID, "chat_messages": [{"uuid": "a", "sender": "human", "text": "q"}]},
        ]
    )
    store = HubStore(tmp_path)
    _capture(store)
    data = archive_coverage(store, result)
    store.close()
    data["warnings"]["<script>bad()</script>"] = 1
    code = r"""
    const fs = require('node:fs');
    const assert = require('node:assert/strict');
    const {JSDOM} = require('jsdom');
    const win = new JSDOM('<main></main>', {runScripts:'outside-only'}).window;
    const host=win.document.querySelector('main');
    const report=JSON.parse(process.argv[2]);
    const calls=[];
    win.STATE={aiShowSources:true};
    win.esc = s => String(s).replaceAll('&','&amp;').replaceAll('<','&lt;');
    win.eval(fs.readFileSync(process.argv[1],'utf8')+'\nwindow.bind=_bindChannelsEvents;window.panel=_aiWebPanel;window.time=_aiTime;');
    win.renderChannels=()=>{host.innerHTML=win.panel()};
    win.loadAIChatSessions=async()=>{};
    win.fetch=async (url,opts)=>{
        calls.push([url,opts.body]);
        return {ok:true,json:async()=>url.endsWith('/coverage')?report:{providers:['chatgpt'],sessions:1,created:1}};
    };
    win.bind(host);win.renderChannels();
    const file=new win.File(['synthetic'], 'conversations.json');
    const input=host.querySelector('input[type=file]');
    Object.defineProperty(input,'files',{value:[file]});
    const click=async (action)=>{
        host.querySelector('[data-ch-action="'+action+'"]').click();
        await new Promise(resolve=>setImmediate(resolve));
    };
    (async()=>{
        await click('ai-compare');
        assert.deepEqual(calls,[['/api/channels/ai_chat/archive/coverage',file]]);
        assert.match(host.textContent,/已识别原始记录 2 条，其中空记录 0 条，共 3 个原始节点/);
        assert.match(host.textContent,/去重后有正文 3 条，仅附件 0 条，正文无法确认 0 条/);
        assert.match(host.textContent,/消息匹配\s+1 \/ 2（50%）/);
        assert.match(host.textContent,/消息匹配\s+1 \/ 3（33.3%）/);
        assert.match(host.textContent,/逐条核实\s+0 \/ 3（0%）/);
        assert.match(host.textContent,/正文可核对 1 条，不符 0 条，未核验 2 条/);
        assert.match(win.time(1700000000000,"conflict"),/时间冲突/);
        assert(!host.querySelector('script'));
        assert.equal(host.querySelector('input[type=file]').files[0],file);
        input.dispatchEvent(new win.Event('change',{bubbles:true}));
        assert(!host.querySelector('#aiCoverage'));
        await click('ai-import');
        assert.deepEqual(calls[1],['/api/channels/ai_chat/archive',file]);
        assert(host.textContent.includes('新增 1'));
        report.reference_type = "ai-chat-reference-v1";
        const manifest = host.querySelector('input[type=file]');
        Object.defineProperty(manifest, 'files', {value: [file]});
        await click('ai-compare');
        assert(host.querySelector('[data-ch-action="ai-import"]').disabled);
        assert(host.textContent.includes('独立清单不会写入'));
        assert(!host.textContent.includes('原始节点'));
        manifest.dispatchEvent(new win.Event('change',{bubbles:true}));
        assert(!host.querySelector('[data-ch-action="ai-import"]').disabled);
        report.reference_type = "archive";
        report.manual_file = {new:2,existing:3,conflicts:4,deleted_skipped:5};
        win.fmtNum = n => Number(n).toLocaleString();
        await click('ai-compare');
        assert.match(host.textContent,/预计新增 2 条 · 本机已有 3 条/);
        assert.match(host.textContent,/已撤回跳过 5 条 · 正文或角色冲突 4 条/);
        assert(!host.textContent.includes("逐条核实"));
        assert(!host.textContent.includes("原始节点"));
        assert.equal(host.querySelector('input[type=file]').files[0],file);
        assert(!host.querySelector('[data-ch-action="ai-import"]').disabled);
        assert(host.textContent.includes('不含附件'));
        win.close();
    })().catch(err=>{ console.error(err);process.exitCode=1; });
    """
    subprocess.run(
        ["node", "-e", code, str(_ASSETS_DIR / "channels.js"), json.dumps(data)],
        check=True,
        cwd=tmp_path,
        env={**os.environ, "NODE_PATH": str(modules)},
        timeout=20,
    )


def _message(**updates):
    return dict(
        dict(id="prompt", role="user", text="Private fixture body prompt", index=0, at=SENT),
        **updates,
    )


def _reference(provider="chatgpt", messages=None):
    return dict(
        provider=provider,
        session_id=SID,
        messages=[_message()] if messages is None else messages,
    )


def _packet(sessions):
    return json.dumps({"schema": "ai-chat-reference-v1", "sessions": sessions}).encode()


def _save_fixture(store, provider="chatgpt", **turn):
    return save_turns(
        store,
        web_events(
            WebObservation(
                provider=provider,
                host=sorted(WEB_HOSTS[provider])[0],
                session=SID,
                observed_at=SENT + 30_000,
                incomplete=False,
                history=True,
                turns=[_message(**turn)],
            )
        ),
    )


def test_reference_uses_weighted_totals_across_all_sites_without_import(tmp_path):
    client = TestClient(create_workbench_app(tmp_path, enable_plugin_scheduler=False))
    store = HubStore(tmp_path)
    for site in WEB_HOSTS:
        _save_fixture(store, site, id=None if site == "yuanbao" else "prompt")
    before = store.list_raw(agent=False)
    sessions = [_reference(site) for site in WEB_HOSTS]
    sessions.extend(
        [
            dict(_reference(messages=[]), session_id="session-list-only"),
            dict(
                _reference(messages=[_message(), _message(id=None, index=1)]), session_id="missing"
            ),
        ]
    )
    packet = _packet(sessions)
    resp = client.post(COMPARE, headers=FILE, content=packet)
    assert resp.status_code == 200
    assert SID not in resp.text and "fixture body" not in resp.text and "prompt" not in resp.text
    report = resp.json()
    n = len(WEB_HOSTS)
    assert report["reference_type"] == "ai-chat-reference-v1"
    assert set(report["by_provider"]) == set(WEB_HOSTS)
    assert report["recall"] == {
        "sessions": n / (n + 2),
        "messages": (n - 1) / (n + 1),
        "verified": (n - 1) / (n + 2),
    }
    assert report["by_provider"]["chatgpt"]["recall"] == {
        "sessions": 1 / 3,
        "messages": 1 / 2,
        "verified": 1 / 3,
    }
    assert report["by_provider"]["yuanbao"]["messages"]["web_without_id"] == 1
    assert report["messages"]["export_without_id"] == 1
    assert report["messages"]["verified"] == n - 1
    assert client.post(BASE, headers=FILE, content=packet).status_code == 422
    assert store.list_raw(agent=False) == before
    store.close()


@pytest.mark.parametrize("archive_first", [True, False])
def test_import_cannot_supply_or_repair_web_body_and_position(tmp_path, archive_first):
    store = HubStore(tmp_path)
    archive = parse_archive_data([_archive()])
    if archive_first:
        save_turns(store, archive.events)
    _save_fixture(store, text="Only seen in the browser", index=5)
    save_turns(store, archive.events)
    report = archive_coverage(store, archive)
    msg = report["messages"]
    assert msg["matched"] == msg["body_checked"] == msg["body_mismatch"] == 1
    assert msg["order_checked"] == msg["order_mismatch"] == 1
    assert msg["verified"] == 0
    store.rebuild_from_l0()
    assert archive_coverage(store, archive) == report
    store.close()


@pytest.mark.parametrize(
    ("status", "source", "conflicts"), [("conflict", None, 1), ("recorded", "activity", 0)]
)
def test_legacy_web_proof_has_unknown_body_order_and_untrusted_time(
    tmp_path, status, source, conflicts
):
    store = HubStore(tmp_path)
    archive = parse_archive_data([_archive()])
    # A legacy import retained only an ID, without its webpage digest or position.
    archive.events[0].context.update(
        web_observed=True,
        web_message_id="prompt",
        web_timestamp_status=status,
        web_timestamp_source=source,
        web_timestamp_ms=SENT,
    )
    save_turns(store, archive.events)
    msg = archive_coverage(store, parse_archive_data([_archive()]))["messages"]
    assert msg["matched"] == 1 and msg["time_conflict"] == conflicts
    assert msg["time_checked"] == msg["body_checked"] == msg["order_checked"] == 0
    assert msg["verified"] == 0
    store.close()


def test_no_invented_id_order_body_branch_or_time(tmp_path):
    store = HubStore(tmp_path)
    _save_fixture(store, truncated=True)
    ref = _archive()
    ref["mapping"]["prompt"]["message"].pop("id")
    msg = archive_coverage(store, parse_archive_data([ref]))["messages"]
    assert msg["export_without_id"] == 1
    assert msg["matched"] == msg["verified"] == 0
    ref = _archive()
    ref.pop("current_node")
    msg = archive_coverage(store, parse_archive_data([ref]))["messages"]
    assert msg["unknown_branch"] == 2
    assert msg["matched"] == 1
    assert msg["body_checked"] == msg["order_checked"] == msg["verified"] == 0
    path = tmp_path / "reference.json"
    path.write_bytes(_packet([_reference(messages=[{"id": "prompt", "role": "user"}])]))
    msg = archive_coverage(store, parse_coverage_file(path))["messages"]
    assert msg["matched"] == 1
    assert msg["body_checked"] == msg["time_checked"] == msg["order_checked"] == 0
    assert msg["verified"] == 0
    store.close()


def test_order_uses_active_visible_path_and_retains_withdrawn_gaps(tmp_path):
    store = HubStore(tmp_path)
    _capture(store, dated=True)
    _save_fixture(store, role="assistant", text="Private fixture body answer", id="answer", index=1)
    ref = _archive()
    answer = ref["mapping"].pop("answer")
    ref["mapping"]["other"] = {**answer, "message": {**answer["message"], "id": "other"}}
    ref["mapping"]["answer"] = answer
    archive = parse_archive_data([ref])
    msg = archive_coverage(store, archive)["messages"]
    assert msg["alternate"] == 1
    assert msg["verified"] == msg["order_checked"] == 2
    prompt = next(r for r in store.list_raw(agent=False) if r["context"]["role"] == "user")
    store.delete_raw(prompt["id"])
    msg = archive_coverage(store, archive)["messages"]
    assert msg["withdrawn"] == msg["verified"] == 1
    store.close()


def test_repeated_web_position_does_not_verify_order(tmp_path):
    store = HubStore(tmp_path)
    _save_fixture(store)
    _save_fixture(store, id="another")
    msg = archive_coverage(store, parse_archive_data([_archive()]))["messages"]
    assert msg["matched"] == msg["order_conflict"] == 1
    assert msg["order_checked"] == msg["verified"] == 0
    store.close()


def test_independent_exports_cannot_join_two_active_replies(tmp_path):
    store = HubStore(tmp_path)
    _capture(store, dated=True)
    first, second = _archive(), _archive()
    second["mapping"]["answer"]["message"]["id"] = "different-answer"
    archive = parse_archive_data([first, second])
    msg = archive_coverage(store, archive)["messages"]
    assert msg["unknown_branch"] == msg["visible_reference"] == 3
    assert msg["matched"] == 1 and msg["verified"] == msg["order_checked"] == 0
    store.close()


def test_reference_schema_and_ambiguous_inputs_fail_closed(tmp_path):
    client = TestClient(create_workbench_app(tmp_path, enable_plugin_scheduler=False))
    for sessions in (
        [],
        [_reference("unlisted")],
        [_reference(), _reference()],
        [dict(_reference(), path="do-not-read")],
        [_reference(messages=[_message(), _message(index=1)])],
        [_reference(messages=[_message(), _message(id="other")])],
        [_reference(messages=[_message(at=True)])],
        [_reference(messages=[_message(at=SENT // 1000)])],
        [_reference(messages=[_message(at=253_402_300_800_000)])],
        [_reference(messages=[_message(role="tool")])],
        [_reference(messages=[_message(index=-1)])],
    ):
        resp = client.post(COMPARE, headers=FILE, content=_packet(sessions))
        assert resp.status_code == 422 and SID not in resp.text and "fixture" not in resp.text
    changed = _archive()
    changed["mapping"]["prompt"]["message"]["create_time"] += 2
    with pytest.raises(ArchiveError, match="archive_message_conflict"):
        parse_archive_data([_archive(), changed])


def _claude_pair():
    return {
        "uuid": SID,
        "current_leaf_message_uuid": "answer",
        "chat_messages": [
            dict(
                uuid="prompt", sender="human", text="Private fixture body prompt", created_at=SENT
            ),
            dict(
                uuid="answer",
                sender="assistant",
                text="Reply",
                created_at=SENT,
                parent_message_uuid="prompt",
            ),
        ],
    }


@pytest.mark.parametrize("parent", [None, "missing", "00000000-0000-0000-0000-000000000000"])
def test_claude_leaf_without_parent_chain_cannot_remove_the_prompt(tmp_path, parent):
    doc = _claude_pair()
    answer = doc["chat_messages"][1]
    if parent is None:
        answer.pop("parent_message_uuid")
    else:
        answer["parent_message_uuid"] = parent
    result = parse_archive_data([doc])
    assert result.warnings["missing_parent"] == 1
    assert all(event.context["branch_status"] == "unknown" for event in result.events)
    store = HubStore(tmp_path)
    _save_fixture(store, "claude-web", role="assistant", text="Reply", id="answer")
    report = archive_coverage(store, result)
    m = report["messages"]
    assert m["matched"] == 1
    assert m["visible_reference"] == m["reference"] == m["unknown_branch"] == 2
    assert m["verified"] == m["alternate"] == m["order_checked"] == 0
    store.close()


def test_claude_proven_fork_still_excludes_only_the_other_branch(tmp_path):
    doc = _claude_pair()
    prompt, answer = doc["chat_messages"]
    doc["chat_messages"] = [
        dict(answer, parent_message_uuid="hidden"),
        dict(answer, uuid="another"),
        dict(uuid="hidden", sender="system", parent_message_uuid="prompt"),
        dict(uuid="detached", sender="system"),
        prompt,
    ]
    store = HubStore(tmp_path)
    _save_fixture(store, "claude-web")
    _save_fixture(store, "claude-web", role="assistant", text="Reply", id="answer", index=1)
    m = archive_coverage(store, parse_archive_data([doc]))["messages"]
    assert m["verified"] == m["visible_reference"] == 2
    assert m["alternate"] == 1 and not m["unknown_branch"]
    store.close()


def test_claude_uncertain_flat_text_stays_in_denominator_without_revealing_content(tmp_path):
    doc = _claude_pair()
    doc["chat_messages"][1].update(
        text="Do not surface this flat field",
        content=[dict(type="tool_use", input={"query": "Do not surface this argument"})],
    )
    doc["chat_messages"].append(
        dict(
            uuid="again", sender="human", text="Next", created_at=SENT, parent_message_uuid="answer"
        )
    )
    doc["current_leaf_message_uuid"] = "again"
    result = parse_archive_data([doc, doc])
    assert len(result.events) == 2 and "Do not surface" not in repr(result)
    assert "Do not surface" not in repr(result.scope)
    store = HubStore(tmp_path)
    _save_fixture(store, "claude-web")
    _save_fixture(store, "claude-web", text="Next", id="again", index=1)
    report = archive_coverage(store, result)
    m = report["messages"]
    assert m["visible_reference"] == m["reference"] == 3
    assert m["matched"] == m["body_checked"] == 2
    # Only the prefix preceding a possible gap has a verifiable absolute position.
    assert m["order_checked"] == m["verified"] == 1
    assert report["recall"]["verified"] == 1 / 3
    assert report["archive_scope"] == {
        "records": 2,
        "nodes": 6,
        "empty_records": 0,
        "body_turns": 2,
        "attachment_only": 0,
        "ambiguous_body": 1,
    }
    assert "Do not surface" not in json.dumps(report)
    store.close()


def test_session_only_archive_is_comparable_but_cannot_import(tmp_path):
    client = TestClient(create_workbench_app(tmp_path, enable_plugin_scheduler=False))
    empty = dict(
        uuid=SID,
        chat_messages=[],
        messages=[dict(uuid="not-a-turn", sender="human", text="Ignore sibling data")],
    )
    data = json.dumps([empty, empty, dict(empty, uuid="another")]).encode()
    result = client.post(COMPARE, headers=FILE, content=data)
    assert result.status_code == 200 and SID not in result.text
    assert result.json()["sessions"]["reference"] == 2
    assert result.json()["archive_scope"]["empty_records"] == 3
    assert result.json()["archive_scope"]["nodes"] == 0
    assert result.json()["recall"] == {"sessions": 0, "messages": None, "verified": None}
    assert client.post(BASE, headers=FILE, content=data).status_code == 422
    store = HubStore(tmp_path)
    assert store.list_raw(agent=False) == []
    store.close()


def test_attachment_only_keeps_a_gap_and_empty_turn_is_only_a_raw_node(tmp_path):
    doc = _claude_pair()
    prompt, answer = doc["chat_messages"]
    prompt.update(text=" ", files=[{"name": "private-filename"}])
    doc["chat_messages"].append(dict(answer, text="", uuid="empty"))
    client = TestClient(create_workbench_app(tmp_path, enable_plugin_scheduler=False))
    data = json.dumps([doc]).encode()
    response = client.post(COMPARE, headers=FILE, content=data)
    assert response.status_code == 200 and "private-filename" not in response.text
    report = response.json()
    assert report["archive_scope"] == {
        "records": 1,
        "nodes": 3,
        "empty_records": 0,
        "body_turns": 1,
        "attachment_only": 1,
        "ambiguous_body": 0,
    }
    assert report["messages"]["visible_reference"] == 2
    assert report["messages"]["verified"] == 0
    assert client.post(BASE, headers=FILE, content=data).json()["turns"] == 1


def test_empty_copy_cannot_restore_withdrawn_session(tmp_path):
    doc = _claude_pair()
    doc["chat_messages"].pop()
    doc["current_leaf_message_uuid"] = "prompt"
    empty = dict(uuid=SID, chat_messages=[])
    result = parse_archive_data([doc, empty, dict(empty, uuid="another")])
    assert result.sessions == 1  # Import still counts only sessions with saved turns.
    store = HubStore(tmp_path)
    _save_fixture(store, "claude-web")
    assert archive_coverage(store, result)["sessions"]["reference"] == 2
    store.delete_raw(store.list_raw(agent=False)[0]["id"])
    report = archive_coverage(store, result)
    assert report["messages"]["withdrawn"] == 1
    assert report["sessions"]["reference"] == 1 and report["sessions"]["matched"] == 0
    assert report["messages"]["visible_reference"] == 0
    store.close()
