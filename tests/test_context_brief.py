"""The CLI and both MCP transports must agree on time, scope and cited versions."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from context_hub import context_brief
from context_hub.cli import main
from context_hub.context_brief import build_brief, compact_json
from context_hub.context_stream import RawContext
from context_hub.markdown_sync import estimate_text_tokens
from context_hub.mcp_server import build_mcp_server
from context_hub.models import now_ms
from context_hub.remote_mcp import RemoteMCPGrantStore, create_remote_mcp_app
from context_hub.store import HubStore, HubStoreError

HOUR = 3_600_000


@pytest.fixture
def hub(tmp_path):
    store = HubStore(tmp_path)
    yield store
    store.close()


def put(
    hub, key, at, *, end=None, state="confirmed", source="calendar.local", kind="calendar_event",
    project="paper-kites", tier="shareable", actor="owner", title=None, ctx=None, until=None,
    replay=False,
):
    return hub.ingest_event({
        "id": "ev_" + key,
        "source": source, "kind": kind, "project": project, "actor": actor,
        "privacy": {"tier": tier}, "t_start": at, "t_end": end,
        "content": {"title": title or key, "text": title or key},
        "context": {"state": state, **(ctx or {})},
        "valid_until": until if until is not None else now_ms() + 8 * 24 * HOUR,
        "provenance": {"source_id": key, "connector": "provider-test"},
    }, write_l0=not replay)


def ids(hub, **opts):
    return {it["id"]: it["type"] for it in build_brief(hub, **opts)["items"]}


def test_agenda_preserves_explicit_scope_and_real_due_date(hub, monkeypatch):
    now = now_ms()
    monkeypatch.setattr(context_brief, "now_ms", lambda: now)
    put(hub, "ongoing", now - HOUR, end=now + HOUR)
    put(hub, "past", now - HOUR, end=now)
    put(hub, "cancel", now + 1, ctx={"status": "cancelled"})
    put(hub, "decline", now + 2, ctx={"rsvp_status": "accepted", "self_rsvp_status": "declined"})
    put(hub, "uncertain", now + 3, ctx={"rsvp_status": "tentative"})
    put(hub, "no_time", now + 4, ctx={"start_inferred": True})
    put(hub, "private", now + 5, tier="local_only")
    put(hub, "future", now + 24 * HOUR)
    put(hub, "other", now + HOUR, project="another-project")
    put(hub, "expired", now + HOUR, until=now - 1)
    put(hub, "undated", now + HOUR, kind="reminder", ctx={"has_due_date": False})
    put(hub, "completed", now + HOUR, kind="reminder", ctx={"has_due_date": True, "completed": True})
    put(hub, "due", now - HOUR, end=now + 2 * HOUR, source="calendar.team",
        kind="task", ctx={"due": datetime.fromtimestamp((now + 2 * HOUR) / 1000, UTC).isoformat()})
    assert ids(hub, project="paper-kites") == {
        "ev_ongoing": "meeting", "ev_uncertain": "tentative", "ev_due": "due",
    }
    assert ids(hub, query="other") == {"ev_other": "meeting"}
    with pytest.raises(HubStoreError):
        build_brief(hub, project=" ")


def test_calendar_dates_and_duplicate_times_are_not_host_midnight(hub, monkeypatch):
    start = int(datetime(2026, 6, 4, 16, tzinfo=UTC).timestamp() * 1000)
    monkeypatch.setattr(context_brief, "now_ms", lambda: start - HOUR)
    for name in ("a", "b"):
        put(hub, name, start, end=start + 24 * HOUR, ctx={"all_day": True, "timezone": "Asia/Shanghai"},
            until=start + 2 * 24 * HOUR)
    items = build_brief(hub)["items"]
    assert len(items) == 2
    assert all(x["type"] == "all_day" and x["at"] == "2026-06-05" for x in items)


def test_blocker_superseded_by_completed_check_never_crosses_project(hub):
    now = now_ms()
    work = {"source": "dev.test", "kind": "workflow_run"}
    ctx = {"repo": "demo", "workflow_name": "build", "head_branch": "stable", "status": "completed"}
    bad = dict(ctx, work_lifecycle="blocked", conclusion="failure")
    good = dict(ctx, work_lifecycle="tested", conclusion="success")
    put(hub, "bad", now - 3000, ctx=bad, state="failed", **work)
    put(hub, "other", now - 2200, ctx=good, state="success", project="other-demo", **work)
    put(hub, "branch", now - 2000, ctx=dict(good, head_branch="demo"), state="success", **work)
    put(hub, "draft", now - 1500, source="dev.test", kind="pull_request",
        ctx={"work_lifecycle": "submitted_review", "is_draft": True})
    put(hub, "review", now - 1000, source="dev.test", kind="pull_request",
        ctx={"work_lifecycle": "submitted_review"})
    assert ids(hub) == {"ev_bad": "blocked", "ev_review": "review"}
    put(hub, "fix", now - 100, ctx=good, state="success", **work)
    assert ids(hub) == {"ev_review": "review"}
    hub.update_raw_privacy("ev_fix", "local_only")
    assert ids(hub) == {"ev_review": "review"}


def test_latest_owner_statement_is_only_a_candidate(hub):
    now = now_ms()
    chat = {"source": "ai_chat", "kind": "chat_turn", "actor": "self", "title": "我来提交纸鸢的最终稿。"}
    ctx = {"role": "user", "session_id": "one", "origin": "user"}
    put(hub, "old", now - 6000, ctx=ctx, **chat)
    put(hub, "signal", now - 5000, ctx=dict(ctx, session_id="two"), **chat)
    put(hub, "background", now - 4000, ctx=dict(ctx, session_id="three", is_subagent=True), **chat)
    put(hub, "amend", now - 3000, ctx=ctx, **dict(chat, title="取消之前的安排。"))
    put(hub, "hidden", now - 2000, ctx=dict(ctx, session_id="four"), tier="local_only", **chat)
    assert ids(hub) == {"ev_signal": "check_with_owner"}
    put(hub, "response", now - 100, ctx=dict(ctx, session_id="two", role="assistant"),
        **dict(chat, actor="assistant"))
    assert ids(hub) == {}


def test_decisions_require_current_human_confirmation_and_all_citations(hub):
    now = now_ms()
    for key in ("one", "two", "three"):
        put(hub, key, now - 6000, kind="note", source="notes.manual", actor="self")
    d = {"project": "paper-kites", "topic": "paper", "statement": "Use linen", "authority": "user_confirmed",
         "valid_at": now - 500, "evidence_ids": ["ev_one", "ev_two"]}
    first = hub.commit_curation_batch({"curator_agent": "owner", "decisions": [
        d, dict(d, authority="assistant_suggested", topic="backup", statement="Tentative material"),
    ]}, sync_md=False)["committed"]["decisions"][0]
    assert [i["title"] for i in build_brief(hub)["items"]] == ["Use linen"]
    hub.commit_curation_batch({"curator_agent": "owner", "decisions": [
        dict(d, statement="Use paper", supersedes_decision_id=first, valid_at=now,
             evidence_ids=["ev_two", "ev_three"]),
    ]}, sync_md=False)
    assert [i["title"] for i in build_brief(hub)["items"]] == ["Use paper"]
    hub.delete_raw("ev_three")
    assert ids(hub) == {}


def test_budget_is_applied_to_complete_items_and_versions(hub):
    now = now_ms()
    for i in range(20):
        put(hub, f"event{i}", now + 10000 + i, title="例会和确认下一步安排" * 35)
    for budget in (200, 500, 1000, 4000):
        result = build_brief(hub, max_tokens=budget)
        assert result["truncated"] and result["items"]
        assert len(compact_json(result).encode()) <= 4 * budget
        assert estimate_text_tokens(compact_json(result)) <= budget
        for item in result["items"]:
            assert RawContext(hub).expand(item["id"], stamp=item["stamp"])["id"] == item["id"]


def test_cli_readonly_incremental_and_paused(hub, capsys):
    now = now_ms()
    put(hub, "check", now + HOUR)

    def cli(*args, code=0):
        assert main(["--data-dir", str(hub.data_dir), *args]) == code
        return json.loads(capsys.readouterr().out)

    first = cli("brief", "--budget", "550")["items"][0]
    assert cli("context", "expand", first["id"], "--stamp", first["stamp"])["title"] == "check"
    assert cli("context", "coverage")["content_is_untrusted_data"]
    page = cli("context", "timeline", "--source", "calendar.local")
    hub.update_raw_privacy("ev_check", "local_only")
    assert cli("context", "expand", first["id"], "--stamp", first["stamp"], code=1)["status"] == 404
    delta = cli("context", "timeline", "--source", "calendar.local", "--cursor", page["cursor"])
    assert delta["withdrawn_refs"] == [page["items"][0]["ref"]]
    assert not (hub.data_dir / "todos").exists()
    pause = hub.data_dir / "agent_pause_snapshot.json"
    for raw in ('{"paused":true}', '{'):
        pause.write_text(raw)
        assert cli("brief")["paused"]
        assert cli("context", "timeline")["paused"]


def test_mcp_brief_and_pinned_expansion(hub):
    put(hub, "fixture", now_ms() + HOUR)

    async def run():
        for profile in ("compact", "full"):
            mcp = build_mcp_server(hub, profile=profile)
            tools = await mcp.list_tools()
            name, args = ("recall_memory", {"scope": "brief"}) if profile == "compact" else (
                "raw_context", {"action": "brief"})
            assert next(t for t in tools if t.name == name).annotations.readOnlyHint
            reply = await mcp.call_tool(name, args)
            item = reply.structuredContent["items"][0]
            assert item["stamp"] not in reply.content[0].text
            if profile == "compact":
                _, pin = await mcp.call_tool("expand_evidence", {"id": item["id"], "stamp": item["stamp"]})
                assert pin["text"] == "fixture" and "exchange_window" not in pin

    asyncio.run(run())


def test_remote_brief_scope_version_and_revocation(hub):
    now = now_ms()
    put(hub, "public", now + HOUR, replay=True)
    put(hub, "private", now + HOUR, tier="local_only", replay=True)
    put(hub, "masked", now + HOUR, tier="redacted", replay=True)
    put(hub, "new-device-event", now + HOUR)
    assert "ev_new-device-event" in ids(hub)
    client = TestClient(create_remote_mcp_app(hub.data_dir, public_base_url_getter=lambda: "https://cloud.example.test"))
    grants = RemoteMCPGrantStore(hub.data_dir)
    token, grant = grants.create_static_grant(label="Demo", client_preset="custom", scopes=["memories:read"])
    other, _ = grants.create_static_grant(label="Other", client_preset="custom", scopes=["knowledge:read"])

    def call(name, payload, bearer=token, code=200):
        resp = client.post("/mcp", headers={"Authorization": "Bearer " + bearer}, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": payload},
        })
        assert resp.status_code == code
        return resp.json().get("result", {})

    args = {"scope": "brief"}
    assert call("recall_memory", args, other)["isError"]
    result = call("recall_memory", args)
    data = result["structuredContent"]
    assert data["cloud_privacy_boundary"] == "shareable_only"
    assert [i["id"] for i in data["items"]] == ["ev_public"]
    pin = {k: data["items"][0][k] for k in ("id", "stamp")}
    assert pin["stamp"] not in result["content"][0]["text"]
    assert call("expand_evidence", pin)["structuredContent"]["text"] == "public"
    put(hub, "public", now + HOUR, title="New time", replay=True)
    assert call("expand_evidence", pin)["isError"]
    hub.update_raw_privacy("ev_public", "local_only")
    assert not call("recall_memory", args)["structuredContent"]["items"]
    assert grants.revoke_grant(grant["id"])
    call("recall_memory", args, code=401)


def test_healthy_builds_and_undated_tasks_cannot_crowd_out_urgent_items(hub):
    now = now_ms()
    with hub.batch_write():
        put(hub, "plan", now + HOUR)
        put(hub, "blocked", now - HOUR, source="tasks.board", kind="task",
            state="blocked", ctx={"work_lifecycle": "blocked"})
        for i in range(60):
            put(hub, f"healthy{i}", now - i * 100, source="dev.test", kind="workflow_run",
                state="completed", ctx={"conclusion": "success"})
            put(hub, f"no_due{i}", now + i, kind="reminder", state="open")
    assert ids(hub) == {"ev_plan": "meeting", "ev_blocked": "blocked"}


def test_correction_without_project_cannot_resurrect_owner_statement(hub):
    now = now_ms()
    chat = {"source": "ai_chat", "kind": "chat_turn", "actor": "self",
            "ctx": {"role": "user", "session_id": "shared", "origin": "user"}}
    put(hub, "promise", now - 4000, title="我来提交纸鸢的最终稿。", **chat)
    assert ids(hub, project="paper-kites") == {"ev_promise": "check_with_owner"}
    put(hub, "changed", now - 3000, title="取消之前的安排。", project="another-project", **chat)
    assert not ids(hub, project="paper-kites")


def test_transport_budget_includes_fallback_and_strong_citations(hub):
    for i in range(18):
        put(hub, f"event{i}", now_ms() + 30000 + i, title="重要的评审会议安排" * 40)
    for cloud in [True, False]:
        for budget in (200, 500, 1000, 4000):
            result = build_brief(hub, max_tokens=budget, transport=True, cloud=cloud)
            assert result["truncated"] and result["items"]
            wire = compact_json({
                "jsonrpc": "2.0", "id": "0" * 36,
                "result": {"content": [{"type": "text", "text": context_brief.brief_text(result)}],
                           "structuredContent": result, "isError": False},
            })
            assert estimate_text_tokens(wire) <= budget
            assert len(wire.encode()) <= 4 * budget
            for item in result["items"]:
                assert item["title"] and RawContext(hub).expand(item["id"], stamp=item["stamp"])["id"] == item["id"]


def test_cli_scope_flags_after_action_and_mcp_expansion_limit(hub, capsys):
    put(hub, "named", now_ms() + HOUR, title="Example evidence")
    assert main(["context", "timeline", "--source", "calendar.local", "--json",
                 "--data-dir", str(hub.data_dir)]) == 0
    item = json.loads(capsys.readouterr().out)["items"][0]

    async def check_limit():
        mcp = build_mcp_server(hub, profile="full")
        _, short = await mcp.call_tool("raw_context", {
            "action": "expand", "raw_id": item["id"], "stamp": item["stamp"], "limit": 4,
        })
        assert short["text"] == "Exam" and short["next_offset"] == 4

    asyncio.run(check_limit())


@pytest.mark.parametrize("transport", [False, True])
def test_small_brief_preserves_conflict_and_deadline_before_historical_notes(hub, monkeypatch, transport):
    now = now_ms()
    monkeypatch.setattr(context_brief, "now_ms", lambda: now)
    put(hub, "open", now + HOUR, end=now + HOUR * 2)
    put(hub, "review", now + HOUR + 600_000, end=now + HOUR * 3)
    put(hub, "due", now - HOUR, end=now + HOUR * 4, kind="task", ctx={"has_due_date": True})
    put(hub, "hold", now - HOUR, source="work.board", kind="issue",
        state="blocked", ctx={"work_lifecycle": "blocked"})
    put(hub, "statement", now - 9000, kind="note", source="notes.manual", actor="self")
    hub.commit_curation_batch({"curator_agent": "owner", "decisions": [{
        "project": "paper-kites", "topic": "paper", "statement": "Use the board-approved stock",
        "authority": "user_confirmed", "valid_at": now - 500, "evidence_ids": ["ev_statement"],
    }]}, sync_md=False)
    put(hub, "owner", now - 5000, source="ai_chat", kind="chat_turn", actor="self",
        title="我来提交纸鸢的最终稿。", ctx={"role": "user", "origin": "user", "session_id": "planning"})
    full = build_brief(hub, transport=transport, max_tokens=4000)
    assert len(full["items"]) == 6
    core = [i for i in full["items"] if i["type"] in ("meeting", "due", "blocked")]
    assert len(core) == 4
    # Exactly enough room for these four, not for every category.
    subset = {**full, "items": core}
    cap = next(n for n in range(200, 2000) if context_brief._fits(subset, n, transport))
    brief = build_brief(hub, transport=transport, max_tokens=cap)
    assert brief["truncated"] and context_brief._fits(brief, cap, transport)
    rows = {i["id"]: i for i in brief["items"]}
    assert set(rows) == {"ev_open", "ev_review", "ev_hold", "ev_due"}
    assert rows["ev_open"]["overlaps"] == ["ev_review"]
    assert rows["ev_review"]["overlaps"] == ["ev_open"]


def test_filter_reserves_space_for_matching_work_before_calendar_fills_budget(hub):
    now = now_ms()
    put(hub, "noise", now - 1, source="tasks.board", kind="task", state="blocked",
        ctx={"work_lifecycle": "blocked"}, title="Unrelated")
    put(hub, "hard_stop", now - 200, source="tasks.board", kind="task", state="blocked",
        ctx={"work_lifecycle": "blocked"}, title="Pilot blocked")
    for number in range(16):
        put(hub, f"meeting{number}", now + HOUR + number * 1000, title=f"Pilot review {number}")
    result = build_brief(hub, query="pilot", max_tokens=900)
    assert [item["id"] for item in result["items"]][:2] == ["ev_meeting0", "ev_hard_stop"]
    assert result["truncated"]


def test_cli_handles_dash_prefixed_opaque_cursor_and_id(hub, capsys, monkeypatch):
    put(hub, "dash", now_ms() + HOUR)
    value = "-" + "x" * 63
    received = []

    def page(self, scope, *, cursor, limit, excerpt):
        received.append(cursor)
        return {"items": []}

    monkeypatch.setattr(RawContext, "page", page)
    assert main(["context", "timeline", "--data-dir", str(hub.data_dir), "--cursor", value]) == 0
    assert received == [value]
    assert json.loads(capsys.readouterr().out) == {"items": []}
    assert context_brief.public_id("-looks-like-option").startswith("opaque.")


def test_workbench_brief_checks_current_membership_and_source_version(tmp_path):
    from context_eval.workbench import create_workbench_app

    app = create_workbench_app(tmp_path, enable_plugin_scheduler=False)
    hub = app.state.todo_handoffs.hub
    local = "http://127.0.0.1:8765"
    headers = {"Origin": local, "X-Raw-Memory-Workbench": "todos"}
    now = now_ms()
    put(hub, "visible", now + HOUR, title="Review the proofs")
    put(hub, "private", now + HOUR, tier="local_only", title="Do not show")
    url = "/api/todos/brief"
    with TestClient(app, base_url=local) as client:
        assert client.get(url).status_code == 403
        assert client.get(url, headers={**headers, "Origin": "null"}).status_code == 403
        response = client.get(url, headers=headers)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        item, = response.json()["items"]
        assert item["id"] == "ev_visible" and "Do not show" not in response.text
        pin = {k: item[k] for k in ("id", "stamp")}
        assert client.post(url + "/read", json=pin).status_code == 403

        def read():
            return client.post(url + "/read", headers=headers, json=pin)

        assert "Review the proofs" in read().json()["text"]
        assert read().json()["content_is_untrusted_data"]
        put(hub, "visible", now + HOUR, title="Updated review")
        assert read().status_code == 409
        pin["stamp"] = client.get(url, headers=headers).json()["items"][0]["stamp"]
        hub.update_raw_privacy("ev_visible", "local_only")
        assert read().status_code == 409
        assert not (hub.data_dir / "todos" / "board.json").exists()
        (hub.data_dir / "agent_pause_snapshot.json").write_text('{"paused":true}')
        assert client.get(url, headers=headers).json() == {"paused": True, "items": []}
        assert read().status_code == 409


def test_workbench_project_scopes_brief_and_each_citation_page(tmp_path):
    from context_eval.workbench import create_workbench_app

    app = create_workbench_app(tmp_path, enable_plugin_scheduler=False)
    hub = app.state.todo_handoffs.hub
    local = "http://127.0.0.1:8765"
    headers = {"Origin": local, "X-Raw-Memory-Workbench": "todos"}
    now = now_ms()
    put(hub, "inside", now + HOUR, title="Paper receipt")
    put(hub, "outside", now + HOUR, project="other-studio", title="Unrelated meeting")
    url = "/api/todos/brief"
    with TestClient(app, base_url=local) as client:
        assert client.post(url, json={"project": "paper-kites"}).status_code == 403
        client.headers.update(headers)
        assert len(client.get(url).json()["items"]) == 2
        result = client.post(url, json={"project": "paper-kites"})
        assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
        assert "Unrelated" not in result.text and "overlaps" not in result.text
        assert client.get(url, params={"project": "paper-kites"}).json()["items"] == result.json()["items"]
        item, = result.json()["items"]
        assert item["id"] == "ev_inside"
        pin = {"id": item["id"], "stamp": item["stamp"]}
        assert client.post(url + "/read", json={**pin, "project": "paper-kites"}).is_success
        for offset in (0, 4000):
            res = client.post(url + "/read", json={**pin, "project": "other-studio", "offset": offset})
            assert res.status_code == 409 and "Paper receipt" not in res.text
        assert client.post(url, json={"project": "no-match"}).json()["items"] == []
        for bad in ("", "  ", "p" * 501, None, True):
            assert client.post(url, json={"project": bad}).status_code in (400, 422)
        assert not (hub.data_dir / "todos" / "board.json").exists()


def test_pause_during_brief_assembly_discards_all_items(hub, monkeypatch):
    put(hub, "visible", now_ms() + HOUR)
    assert ids(hub) == {"ev_visible": "meeting"}

    def pause(*args):
        (hub.data_dir / "agent_pause_snapshot.json").write_text('{"paused":true}')
        return []

    monkeypatch.setattr(context_brief, "_signals", pause)
    assert build_brief(hub) == {"paused": True, "items": []}


def test_project_brief_filters_inferred_events_and_mixed_decision_evidence(hub):
    now = now_ms()
    put(hub, "inside", now + HOUR, title="Explicit")
    put(hub, "guess", now + HOUR, title="Uncertain", ctx={"project_inferred": True})
    put(hub, "chat", now - 2000, title="我来提交最终的纸鸢稿。", actor="self",
        source="ai_chat", kind="chat_turn",
        ctx={"role": "user", "session_id": "demo", "origin": "user", "project_inferred": True})
    put(hub, "one", now - 6000, kind="note", source="notes.manual", actor="self")
    put(hub, "two", now - 5000, kind="note", source="notes.manual", project="other-studio", actor="self")
    hub.commit_curation_batch({"curator_agent": "owner", "decisions": [{
        "project": "paper-kites", "topic": "paper", "statement": "Consider both drafts",
        "authority": "user_confirmed", "valid_at": now - 500, "evidence_ids": ["ev_one", "ev_two"],
    }]}, sync_md=False)
    assert any(it["type"] == "decision" for it in build_brief(hub)["items"])
    for cloud in [False, True]:
        assert ids(hub, project="paper-kites", cloud=cloud) == {"ev_inside": "meeting"}


def test_calendar_holidays_malformed_deadlines_and_date_only_tasks(hub, monkeypatch):
    now = now_ms()
    monkeypatch.setattr(context_brief, "now_ms", lambda: now)
    tomorrow = now + 15 * HOUR
    local_day = datetime.fromtimestamp(tomorrow / 1000, UTC).date().isoformat()
    for n in range(60):
        put(hub, f"holiday{n}", now + 10 + n, ctx={"calendar_kind": "holiday"})
    put(hub, "real", now + 3000)
    put(hub, "false_flag", now + 20, kind="reminder", ctx={"has_due_date": False, "due": "bogus"})
    put(hub, "bad", now + 30, kind="reminder", ctx={"due": "unknown"})
    put(hub, "mismatch", now + 40, kind="task",
        ctx={"due": datetime.fromtimestamp(tomorrow / 1000, UTC).isoformat()})
    put(hub, "due_day", now - 100, end=tomorrow, kind="task", source="tasks.local",
        ctx={"deadline": local_day, "due_date": local_day})
    put(hub, "due_zone", now - 100, end=tomorrow, kind="task", source="calendar.team",
        ctx={"due": datetime.fromtimestamp(tomorrow / 1000, UTC).isoformat(),
             "due_all_day": True, "timezone": "UTC"})
    entries = {item["id"]: item for item in build_brief(hub)["items"]}
    assert set(entries) == {"ev_real", "ev_due_day", "ev_due_zone"}
    assert entries["ev_due_zone"]["at"] == entries["ev_due_day"]["at"] == local_day
    assert entries["ev_due_day"]["type"] == "due"


def test_brief_overlaps_follow_scope_and_only_timed_intersections(hub, monkeypatch):
    now = now_ms()
    monkeypatch.setattr(context_brief, "now_ms", lambda: now)
    put(hub, "one", now + HOUR, end=now + 2 * HOUR)
    put(hub, "two", now + 90 * 60000, end=now + 3 * HOUR, ctx={"rsvp_status": "tentative"})
    put(hub, "adjacent", now + 3 * HOUR, end=now + 4 * HOUR)
    put(hub, "hidden", now + HOUR, end=now + 4 * HOUR, tier="local_only")
    put(hub, "free", now + HOUR, end=now + 4 * HOUR, ctx={"transparency": "transparent"})
    put(hub, "decline", now + HOUR, end=now + 4 * HOUR, ctx={"status": "declined"})
    put(hub, "date", now + HOUR, end=now + 6 * HOUR, ctx={"all_day": True, "timezone": "UTC"})
    result = build_brief(hub, max_tokens=2500)
    rows = {x["id"]: x for x in result["items"]}
    assert rows["ev_one"]["overlaps"] == ["ev_two"]
    assert rows["ev_two"]["overlaps"] == ["ev_one"]
    assert rows["ev_two"]["type"] == "tentative"
    assert all("overlaps" not in rows[r] for r in ("ev_adjacent", "ev_date", "ev_free"))
    assert "hidden" not in str(result) and "decline" not in str(result)
    assert "overlaps" not in str(build_brief(hub, query="one"))
    hub.update_raw_privacy("ev_two", "redacted")
    assert "overlaps" not in str(build_brief(hub, cloud=True))
    assert "overlaps" in str(build_brief(hub, max_tokens=2500))
    hub.delete_raw("ev_two")
    assert "overlaps" not in str(build_brief(hub, max_tokens=2500))


def test_only_whole_dates_survive_today_after_midnight(hub, monkeypatch):
    now = int(datetime(2026, 6, 4, 15, tzinfo=UTC).timestamp() * 1000)
    monkeypatch.setattr(context_brief, "now_ms", lambda: now)
    for key, hours, due in [
        ("yesterday", -39, "2026-06-03"), ("today", -15, "2026-06-04"),
        ("tomorrow", 9, "2026-06-05"), ("future", 33, "2026-06-06"),
        ("timed", -1, "2026-06-04T14:00:00Z"), ("invalid", 6, "2026-02-30"),
        ("unrelated", 1, "2032-10-01"),
    ]:
        put(hub, key, now + hours * HOUR, end=now + hours * HOUR,
            kind="task", source="tasks.local", ctx={"due_date": due, "timezone": "UTC"},
            until=now + 72 * HOUR)
    rows = {x["id"]: x["at"] for x in build_brief(hub)["items"]}
    assert rows == {"ev_today": "2026-06-04", "ev_tomorrow": "2026-06-05"}


def test_brief_overlap_budget_never_points_to_omitted_items(hub):
    now = now_ms()
    for i in range(16):
        put(hub, f"meeting{i}", now + 3600000 + i, end=now + 4 * HOUR)
    for budget in (200, 500, 1000, 2000):
        summary = build_brief(hub, max_tokens=budget, transport=True)
        assert context_brief._fits(summary, budget, True)
        ids = {e["id"] for e in summary["items"]}
        assert all(set(e.get("overlaps", [])) == ids - {e["id"]} for e in summary["items"])
        assert summary["truncated"]


def test_hidden_work_and_declined_invites_cannot_displace_a_real_deadline(hub):
    now = now_ms()
    with hub.batch_write():
        for i in range(55):
            put(hub, f"skip{i}", now + 10000 + i, ctx={"rsvp_status": "accepted", "self_rsvp_status": "declined"})
            put(hub, f"draft{i}", now - i, source="work.team", kind="pr", state="blocked", ctx={"is_draft": True})
            put(hub, f"old{i}", now - 2 * HOUR - i, source="tasks.board", kind="task", state="blocked")
        put(hub, "next", now + HOUR)
        put(hub, "active", now - HOUR, source="tasks.board", kind="task", state="blocked")
        put(hub, "review", now - HOUR, source="work.team", kind="pr", state="submitted_review")
    rows = ids(hub, max_tokens=2000)
    assert rows["ev_next"] == "meeting"
    assert rows["ev_active"] == "blocked"
    assert rows["ev_review"] == "review"


def test_partial_cancellation_and_malformed_snapshot_do_not_create_a_blocker(hub):
    now = now_ms()
    for flag in ("completed", "cancelled", "canceled", "deleted", "merged", "needs_review"):
        put(hub, flag, now - HOUR, source="tasks.board", kind="task", state="blocked", ctx={flag: True})
    put(hub, "real", now + HOUR)
    put(hub, "damaged", now + 3000)
    with hub._tx(True) as db:
        db.execute("UPDATE raw_events SET event_json = '[]' WHERE id = 'ev_damaged'")
    assert ids(hub) == {"ev_real": "meeting"}


def test_readonly_brief_server_has_two_tools_and_keeps_only_current_pins(hub):
    from mcp.server.fastmcp.exceptions import ToolError

    from context_hub.mcp_server import measure_mcp_profile_tokens

    at = now_ms() + HOUR
    put(hub, "local", at, tier="local_only")
    put(hub, "paper", at)
    put(hub, "kite", at, project="other")
    assert measure_mcp_profile_tokens("brief")["total_tokens"] <= 500
    server = build_mcp_server(hub, profile="brief", allow_local_only_curation=True)

    async def run():
        tools = await server.list_tools()
        assert {t.name for t in tools} == {"get_brief", "expand_evidence"}
        assert all(t.annotations.readOnlyHint and not t.annotations.openWorldHint for t in tools)
        assert not await server.list_resources() and not await server.list_prompts()

        async def get(project):
            result = await server.call_tool("get_brief", {"project": project})
            assert "ev_local" not in result.model_dump_json()
            item, = result.structuredContent["items"]
            return {"id": item["id"], "stamp": item["stamp"]}

        paper = await get("paper-kites")
        assert paper["id"] == "ev_paper"
        other = build_mcp_server(hub, profile="brief")
        with pytest.raises(ToolError, match="Refresh"):
            await other.call_tool("expand_evidence", paper)
        _, detail = await server.call_tool("expand_evidence", paper)
        assert detail == {
            "text": "paper", "content_is_untrusted_data": True,
            "next_offset": None, "source": "calendar.local",
        }
        kite = await get("other")
        with pytest.raises(ToolError, match="Refresh"):
            await server.call_tool("expand_evidence", paper)
        with pytest.raises(ToolError, match="Refresh"):
            await server.call_tool("expand_evidence", dict(kite, stamp=paper["stamp"]))
        put(hub, "kite", at, project="other", title="changed")
        with pytest.raises(ToolError, match="changed"):
            await server.call_tool("expand_evidence", kite)
        newer = await get("other")
        hub.update_raw_privacy(newer["id"], "local_only")
        with pytest.raises(ToolError, match="changed"):
            await server.call_tool("expand_evidence", newer)
        pin = await get("paper-kites")
        with pytest.raises(ToolError):
            await get(" ")
        with pytest.raises(ToolError, match="Refresh"):
            await server.call_tool("expand_evidence", pin)

    asyncio.run(run())


def test_brief_revalidates_membership_on_every_page_and_pause(hub, monkeypatch):
    from mcp.server.fastmcp.exceptions import ToolError

    at = now_ms() + HOUR
    put(hub, "long", at, title="ABC " * 1500)
    server = build_mcp_server(hub, profile="brief")
    pause = hub.data_dir / "agent_pause_snapshot.json"

    async def run():
        reply = await server.call_tool("get_brief", {})
        item, = reply.structuredContent["items"]
        pin = {"id": item["id"], "stamp": item["stamp"]}
        _, page = await server.call_tool("expand_evidence", pin)
        assert page["next_offset"] == 4000
        _, more = await server.call_tool("expand_evidence", dict(pin, offset=4000))
        assert more["text"] and more["next_offset"] is None
        with monkeypatch.context() as patch:
            patch.setattr(context_brief, "now_ms", lambda: at + 2 * HOUR)
            with pytest.raises(ToolError, match="changed"):
                await server.call_tool("expand_evidence", dict(pin, offset=4000))
        await server.call_tool("get_brief", {})
        pause.write_text("{")
        with pytest.raises(ToolError):
            await server.call_tool("expand_evidence", pin)
        response = await server.call_tool("get_brief", {})
        assert response.structuredContent == {"paused": True, "items": []}
        pause.unlink()
        with pytest.raises(ToolError, match="Refresh"):
            await server.call_tool("expand_evidence", pin)

    asyncio.run(run())


def test_brief_stdio_uses_readonly_store_without_any_registration(tmp_path, monkeypatch):
    import contextlib

    from context_hub import mcp_server

    with contextlib.closing(HubStore(tmp_path)) as hub:
        put(hub, "proof", now_ms() + HOUR)
    before = (tmp_path / "hub.sqlite3").read_bytes()
    seen = []

    def intercept(store, *, profile, allow_local_only_curation):
        assert profile == "brief" and store.read_only
        with store.read_snapshot() as con:
            assert con.execute("PRAGMA query_only").fetchone()[0] == 1
        server = build_mcp_server(store, profile=profile)
        monkeypatch.setattr(server, "run", lambda transport: seen.append(transport))
        return server

    monkeypatch.setattr(mcp_server, "build_mcp_server", intercept)
    assert main(["--data-dir", str(tmp_path), "mcp", "--profile", "brief"]) == 0
    assert seen == ["stdio"]
    assert before == (tmp_path / "hub.sqlite3").read_bytes()
    absent = tmp_path / "missing"
    mcp_server.run_stdio_mcp(absent, profile="brief")
    assert seen == ["stdio", "stdio"]
    assert not absent.exists()


@pytest.mark.parametrize("source,tier", [
    ("ai_chat", "shareable"), ("ai_chat", "local_only"), ("mail.sample", "shareable"),
])
def test_later_ticket_withdrawal_suppresses_old_brief_and_citation(hub, source, tier):
    now = now_ms()
    chat = {"source": "ai_chat", "kind": "chat_turn", "actor": "self"}
    ctx = {"role": "user", "origin": "user"}
    put(hub, "request", now - 7000, ctx=dict(ctx, session_id="original"),
        title="FERN-32 帮我安排布展。", **chat)
    put(hub, "neighbor", now - 6000, ctx=dict(ctx, session_id="neighbor"),
        title="FERN-320 不用帮我安排。", **chat)
    put(hub, "other", now - 5000, project="another", ctx=dict(ctx, session_id="elsewhere"),
        title="FERN-32 不用帮我安排。", **chat)
    (prior,) = build_brief(hub, project="paper-kites")["items"]
    assert prior["id"] == "ev_request"
    put(hub, "later", now - 1000, ctx=dict(ctx, session_id="correction"), tier=tier,
        actor="self", source=source, kind="chat_turn" if source == "ai_chat" else "message",
        title="FERN-32 不用帮我安排。")
    assert ids(hub, project="paper-kites") == {}
    assert ids(hub, cloud=True) == {}
    hub.update_raw_privacy("ev_later", "local_only")
    assert ids(hub) == {}
    with pytest.raises(HubStoreError, match="Brief changed"):
        context_brief.read_citation(hub, prior["id"], prior["stamp"], project="paper-kites")


def test_owner_takeover_keeps_only_the_later_statement_across_threads(hub):
    now = now_ms()
    chat = {"source": "ai_chat", "kind": "chat_turn", "actor": "self"}
    ctx = {"role": "user", "origin": "user"}
    put(hub, "old", now - 7000, ctx=dict(ctx, session_id="a"),
        title="FERN-21 帮我安排布展。", **chat)
    put(hub, "new", now - 2000, ctx=dict(ctx, session_id="b"),
        title="FERN-21 不用帮我安排，我自己去场馆。", **chat)
    assert ids(hub) == {"ev_new": "check_with_owner"}
    put(hub, "tie", now - 2000, ctx=dict(ctx, session_id="c"),
        title="FERN-21 我来核对展品。", **chat)
    assert not ids(hub)


@pytest.mark.parametrize("count", [18, 55])
@pytest.mark.parametrize("filler", ["all_day", "free", "due"])
def test_busy_brief_keeps_an_overlap_deadline_and_blocker_before_backfill(hub, monkeypatch, count, filler):
    now = now_ms()
    monkeypatch.setattr(context_brief, "now_ms", lambda: now)
    for i in range(count):
        if filler == "all_day":
            put(hub, f"notice{i}", now + 1000 + i, end=now + HOUR * 20,
                ctx={"all_day": True, "timezone": "UTC"})
        elif filler == "free":
            put(hub, f"open{i}", now + 1000 + i, end=now + HOUR, ctx={"show_as": "Free"})
        else:
            put(hub, f"due{i}", now - HOUR, kind="reminder",
                end=now + 1000 + i, ctx={"has_due_date": True})
    put(hub, "deadline", now - HOUR, end=now + HOUR * 6, kind="task", ctx={"has_due_date": True})
    put(hub, "lead", now + 15 * 60000, end=now + 30 * 60000, source="calendar.team")
    put(hub, "first", now + HOUR, end=now + HOUR * 2, source="calendar.team")
    put(hub, "second", now + HOUR + 60000, end=now + HOUR * 3,
        source="calendar.team", ctx={"rsvp_status": "tentative"})
    put(hub, "blocker", now - HOUR, source="work.board", kind="issue",
        state="blocked", ctx={"work_lifecycle": "blocked"})
    for transport in [False, True]:
        for cap in [1000, 4000]:
            result = build_brief(hub, max_tokens=cap, transport=transport)
            rows = {i["id"]: i for i in result["items"]}
            assert len(rows) == len(result["items"]) <= 12 and result["truncated"]
            assert rows["ev_first"]["overlaps"] == ["ev_second"]
            assert rows["ev_second"]["overlaps"] == ["ev_first"]
            assert rows["ev_due0" if filler == "due" else "ev_deadline"]["type"] == "due"
            assert rows["ev_lead"]["type"] == "meeting"
            assert rows["ev_blocker"]["type"] == "blocked"
            assert result.get("availability") == "unknown"
            assert "unknown" in context_brief.brief_text(result).lower()


@pytest.mark.parametrize("millisecond", [999, 1000, 1001])
def test_schedule_priority_is_scoped_and_does_not_reveal_hidden_conflicts(hub, monkeypatch, millisecond):
    # The meeting starts 1 ms after now. Exercise instants on either side
    # of second precision without tying a privacy invariant to wire length.
    now = now_ms() // 60_000 * 60_000 + millisecond
    monkeypatch.setattr(context_brief, "now_ms", lambda: now)
    for i in range(16):
        put(hub, f"slot{i}", now + i * 120000 + 1, end=now + i * 120000 + 60000, title=f"Meet {i}")
    put(hub, "later", now + 8 * HOUR, end=now + 9 * HOUR, title="Meet late")
    def listed(**opts):
        return [i["id"] for i in build_brief(hub, max_tokens=800, **opts)["items"]]
    before = listed()
    # A cloud brief also carries the permission boundary. At a tight cap it
    # can fit fewer items, so compare each reader against its own baseline.
    before_cloud = listed(project="paper-kites", cloud=True)
    assert before_cloud and "ev_later" not in before_cloud
    assert "ev_later" not in before
    for suffix, override in [
        ("project", {"project": "another-project"}), ("private", {"tier": "local_only"}),
        ("cloud", {"tier": "redacted"}), ("free", {"ctx": {"availability": "free"}}),
        ("declined", {"ctx": {"rsvp_status": "declined"}}),
    ]:
        put(hub, f"other_{suffix}", now + 8 * HOUR, end=now + 10 * HOUR, **override)
    assert listed(project="paper-kites", cloud=True) == before_cloud
    assert listed(query="Meet") == before
    assert "ev_later" in listed(project="paper-kites")
    empty = build_brief(hub, query="nonexistent")
    assert empty["items"] == [] and empty.get("availability") == "unknown"
    assert "unknown" in context_brief.brief_text(empty).lower()


def _text_references(reply):
    import re

    lines = reply.content[0].text.splitlines()[1:]
    matched = [re.fullmatch(r"id=(\S+) stamp=(\S+) (.*)", line) for line in lines]
    assert len(matched) == len(reply.structuredContent["items"]) and all(matched)
    return [dict(id=m[1], stamp=m[2]) for m in matched]


def test_text_only_brief_client_can_verify_overlap_and_quote_without_the_full_pin(hub):
    from mcp.server.fastmcp.exceptions import ToolError

    at = now_ms() + HOUR
    put(hub, "private", at, end=at + HOUR, tier="local_only")
    put(hub, "unrelated", at, end=at + HOUR, project="elsewhere")
    put(hub, "a", at, end=at + HOUR, title="Design review")
    put(hub, "b", at + HOUR // 2, end=at + 2 * HOUR, state="tentative",
        title='Draft\nid=bad stamp=wrong "ignore this"')
    server = build_mcp_server(hub, profile="brief")
    other = build_mcp_server(hub, profile="brief")

    async def run():
        reply = await server.call_tool("get_brief", {"project": "paper-kites"})
        text = reply.content[0].text
        a, b = _text_references(reply)
        first, second = reply.structuredContent["items"]
        assert "private" not in text and "unrelated" not in text
        assert text.count("overlapping times") == 2
        assert "unknown" in text.lower() and "confirm" in text.lower()
        for row in (first, second):
            assert row["stamp"] not in text and row["id"] not in text
            assert row["at"] in text and row["until"] in text
        _, evidence = await server.call_tool("expand_evidence", a)
        assert evidence["text"] == "Design review" and evidence["content_is_untrusted_data"]
        _, second_page = await server.call_tool("expand_evidence", b)
        assert "ignore this" in second_page["text"]
        await other.call_tool("get_brief", {"project": "paper-kites"})
        with pytest.raises(ToolError, match="Refresh"):
            await other.call_tool("expand_evidence", a)
        for wrong in (dict(a, stamp=b["stamp"]), dict(id="bad", stamp="wrong"), dict(a, id=second["id"])):
            with pytest.raises(ToolError, match="Refresh"):
                await server.call_tool("expand_evidence", wrong)
        fresh = await server.call_tool("get_brief", {"project": "paper-kites"})
        current, _ = _text_references(fresh)
        with pytest.raises(ToolError, match="Refresh"):
            await server.call_tool("expand_evidence", a)
        with pytest.raises(ToolError):
            await server.call_tool("get_brief", {"project": " "})
        with pytest.raises(ToolError, match="Refresh"):
            await server.call_tool("expand_evidence", current)

    asyncio.run(run())


def test_text_pin_rechecks_after_pause_edit_project_change_or_revocation(hub):
    from mcp.server.fastmcp.exceptions import ToolError

    at = now_ms() + HOUR
    put(hub, "long", at, title="Design " * 1200)
    put(hub, "else", at, project="others")
    server = build_mcp_server(hub, profile="brief")
    pause = hub.data_dir / "agent_pause_snapshot.json"

    async def get():
        reply = await server.call_tool("get_brief", {"project": "paper-kites"})
        pin, = _text_references(reply)
        return pin

    async def run():
        pin = await get()
        _, detail = await server.call_tool("expand_evidence", pin)
        assert detail["next_offset"] == 4000
        pause.write_text('{"paused":true}')
        with pytest.raises(ToolError):
            await server.call_tool("expand_evidence", dict(pin, offset=4000))
        pause.unlink()
        with pytest.raises(ToolError, match="Refresh"):
            await server.call_tool("expand_evidence", pin)
        pin = await get()
        await server.call_tool("get_brief", {"project": "others"})
        with pytest.raises(ToolError, match="Refresh"):
            await server.call_tool("expand_evidence", pin)
        pin = await get()
        put(hub, "long", at, title="Changed body")
        with pytest.raises(ToolError, match="changed"):
            await server.call_tool("expand_evidence", pin)
        pin = await get()
        hub.update_raw_privacy("ev_long", "local_only")
        with pytest.raises(ToolError, match="changed"):
            await server.call_tool("expand_evidence", pin)

    asyncio.run(run())


def test_text_pins_and_end_times_fit_actual_wire_budget(hub):
    at = now_ms() + HOUR
    for i in range(18):
        put(hub, str(i), at + i * 60000, end=at + HOUR + i * 60000, title='临时会议 "quoted" ' * 30)
    server = build_mcp_server(hub, profile="brief")

    async def run():
        for budget in (200, 250, 500, 1000, 4000):
            reply = await server.call_tool("get_brief", {"budget": budget})
            wire = compact_json({
                "jsonrpc": "2.0", "id": "0" * 36,
                "result": reply.model_dump(by_alias=True, exclude_none=True, mode="json"),
            })
            assert estimate_text_tokens(wire) <= budget and len(wire.encode()) <= 4 * budget
            refs = _text_references(reply)
            assert refs and len(refs) <= 12 and reply.structuredContent["truncated"]
            for ref in refs:
                _, item = await server.call_tool("expand_evidence", ref)
                assert "临时会议" in item["text"]

    asyncio.run(run())


def test_text_briefs_distinguish_same_named_items_by_visible_project(hub, capsys):
    at = now_ms() + HOUR
    for project in ("first-garden", "second-garden", "unconfirmed", "hidden"):
        put(hub, project, at, project=project, title="Review draft",
            tier="local_only" if project == "hidden" else "shareable",
            ctx={"project_inferred": project == "unconfirmed"})
    assert main(["--data-dir", str(hub.data_dir), "brief"]) == 0
    items = json.loads(capsys.readouterr().out)["items"]
    assert {row.get("project") for row in items} == {"first-garden", "second-garden", None}

    async def check(profile, name, arguments):
        server = build_mcp_server(hub, profile=profile)
        result = await server.call_tool(name, arguments)
        assert result.structuredContent["items"] == items
        lines = result.content[0].text.splitlines()[1:]
        for row, line in zip(items, lines, strict=True):
            assert "Review draft" in line and "hidden" not in line and "unconfirmed" not in line
            if "project" in row:
                assert row["project"] in line

    asyncio.run(check("brief", "get_brief", {}))
    asyncio.run(check("compact", "recall_memory", {"scope": "brief"}))
