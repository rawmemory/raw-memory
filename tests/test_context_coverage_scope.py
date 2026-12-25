"""Coverage must honor the reader's filters before it reports any counts."""
import asyncio
import json
from contextlib import closing

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from context_hub import context_stream
from context_hub.cli import main
from context_hub.context_stream import RawContext
from context_hub.mcp_server import build_mcp_server
from context_hub.models import now_ms
from context_hub.store import HubStore, HubStoreError

DAY = 86_400_000


@pytest.fixture
def archive(tmp_path, monkeypatch):
    now = now_ms()
    monkeypatch.setattr(context_stream, "now_ms", lambda: now)
    with closing(HubStore(tmp_path / "archive")) as hub:
        def write(name, age, connector, *, project="glass-house", source="ai_chat", session="east",
                  tier="shareable", inferred=False):
            hub.ingest_event({
                "id": "ev_" + name, "source": source,
                "kind": "chat_turn" if source == "ai_chat" else "note",
                "actor": "self", "privacy": {"tier": tier}, "project": project,
                "t_start": now - age, "t_observed": now - max(age // 2, 0),
                "content": {"text": "Evidence " + name},
                "context": {"role": "user", "session_id": session, "project_inferred": inferred},
                "provenance": {"connector": connector, "source_id": name},
            })
        write("pane", DAY, "chat-history/glass")
        write("window", DAY + 1, "chat-history/window")
        write("roof", 2 * DAY, "chat-history/window", session="north")
        write("seed", 3 * DAY, "owner-note", source="notes.manual")
        write("estimate", 4 * DAY, "guessed-origin", inferred=True)
        write("boat", 1000, "other-project", project="paper-sails")
        write("hidden", 200, "private-origin", tier="local_only")
        write("expired_window", 33 * DAY, "old-origin")
        write("future", -1000, "future-origin")
        yield hub, now


def test_full_profile_filters_before_aggregating(archive):
    hub, _ = archive

    async def read():
        server = build_mcp_server(hub, profile="full")

        async def coverage(**kwargs):
            _, result = await server.call_tool("raw_context", {"action": "coverage", **kwargs})
            return result

        report = await coverage(project="glass-house", source="ai_chat", session_id="east")
        assert {r["connector"] for r in report["channels"]} == {"chat-history/glass", "chat-history/window"}
        assert sum(r["available"] for r in report["channels"]) == 2
        assert (await coverage(project="no-archive"))["channels"] == []
        assert (await coverage(source="notes.manual"))["channels"][0]["connector"] == "owner-note"
        assert (await coverage(source="ai_chat", session_id="north"))["channels"][0]["available"] == 1
        for bad in ({"project": " "}, {"source": ""}, {"session_id": "  "}, {"query": "words"},
                    {"until_ms": 1}, {"cursor": "wrong"}, {"since_ms": 2}):
            with pytest.raises(ToolError):
                await coverage(**bad)

    asyncio.run(read())


def test_compact_uses_union_of_visible_days_and_keeps_filter_scope(archive, capsys):
    hub, now = archive
    stream = RawContext(hub)
    detail = stream.coverage(project="glass-house")
    brief = stream.coverage(project="glass-house", compact=True)
    assert not brief["collectors"] and brief["completeness"] == "unknown"
    assert len(brief["channels"]) == 2
    assert not any(word in json.dumps(brief) for word in (
        "connector", "chat-history", "other-project", "private-origin", "glass-house", "Evidence",
        "unobserved", "withheld", "session", "ev_",
    ))
    assert brief["channels"][0] == {
        "source": "ai_chat", "available": 3, "latest_ms": now - DAY, "latest_observed_ms": now - DAY // 2,
        "active_days_utc": len({d for c in detail["channels"] if c["source"] == "ai_chat" for d in c["days_utc"]}),
    }
    assert sum(c["available"] for c in brief["channels"]) == sum(c["available"] for c in detail["channels"]) == 4
    assert len(json.dumps(brief)) < len(json.dumps(detail)) / 2
    assert main(["context", "coverage", "--data-dir", str(hub.data_dir), "--compact",
                 "--project", "glass-house", "--session-id", "east", "--source", "ai_chat"]) == 0
    received = json.loads(capsys.readouterr().out)
    assert received == stream.coverage(project="glass-house", source="ai_chat", session_id="east", compact=True)

    async def compare():
        server = build_mcp_server(hub, profile="full")
        _, value = await server.call_tool("raw_context", {
            "action": "coverage", "project": "glass-house", "compact": True,
        })
        assert value == brief

    asyncio.run(compare())


def test_coverage_includes_both_endpoints_but_no_future_or_older_evidence(archive):
    hub, now = archive
    stream = RawContext(hub)
    for label, stamp in (("exact", now), ("future_tick", now + 1), ("outside", now - DAY - 1)):
        hub.ingest_event({
            "id": "ev_" + label, "source": "notes.manual", "kind": "note",
            "actor": "self", "privacy": {"tier": "shareable"}, "project": "glass-house",
            "t_start": stamp, "t_observed": now, "content": {"text": "Evidence " + label},
            "provenance": {"connector": "notes", "source_id": label},
        })
    result = stream.coverage(days=1, project="glass-house", compact=True)
    assert (result["since_ms"], result["as_of_ms"]) == (now - DAY, now)
    assert [(row["source"], row["available"], row["latest_ms"]) for row in result["channels"]] == [
        ("ai_chat", 1, now - DAY), ("notes.manual", 1, now),
    ]


def test_scoped_coverage_never_returns_collector_or_restricted_only_rows(archive):
    from context_hub.models import CollectorStatusIn

    hub, _ = archive
    hub.update_collector_status(CollectorStatusIn(collector="private-worker", source="ai_chat", status="degraded"))
    stream = RawContext(hub)
    assert stream.coverage(owner=True)["collectors"]
    for opts in [{"project": "glass-house"}, {"source": "ai_chat"}, {"session_id": "east"}, {"compact": True}]:
        assert stream.coverage(owner=True, **opts) == stream.coverage(**opts)
    hub.update_raw_privacy("ev_seed", "local_only")
    assert stream.coverage(project="glass-house", source="notes.manual")["channels"] == []
    assert not stream.coverage(days=1, project="glass-house", source="notes.manual", compact=True)["channels"]
    hub.delete_raw("ev_pane")
    assert sum(x["available"] for x in stream.coverage(project="glass-house")["channels"]) == 2
    for days in (0, 91):
        with pytest.raises(HubStoreError):
            stream.coverage(days=days, compact=True)


def test_owner_project_scope_is_explicit_and_kept_out_of_query_strings(archive):
    from fastapi.testclient import TestClient

    from context_eval.workbench import create_workbench_app

    hub, _ = archive
    app = create_workbench_app(hub.data_dir, enable_plugin_scheduler=False)
    base = "http://127.0.0.1:8765"
    path = "/api/todos/coverage"
    headers = {"Origin": base, "X-Raw-Memory-Workbench": "todos"}
    with TestClient(app, base_url=base) as client:
        body = {"project": "glass-house"}
        assert client.post(path, json=body).status_code == 403
        result = client.post(path, json=body, headers=headers)
        assert result.is_success
        assert sum(x["available"] for x in result.json()["channels"]) == 4
        assert all(label not in result.text for label in (
            "capture_windows", "private-origin", "other-project", "guessed-origin", "Evidence", "glass-house",
        ))
        assert not result.json()["collectors"]
        assert client.post(path, json={"project": "no-archive"}, headers=headers).json()["channels"] == []
        for invalid in ({}, {**body, "source": "ai_chat"}, {"project": ""}, {"project": " "}):
            assert client.post(path, json=invalid, headers=headers).status_code in (400, 422)
        assert client.get(path, headers=headers, params=body).status_code == 422
        assert "capture_windows" in client.get(path, headers=headers).json()


def test_http_coverage_rejects_unsupported_or_repeated_parameters(archive):
    from fastapi.testclient import TestClient

    from context_hub.api import create_app

    hub, _ = archive
    app = create_app(hub.data_dir)
    path = "/api/v2/context/coverage"
    headers = {"Authorization": "Bearer " + app.state.agent_token}
    with TestClient(app, headers=headers) as client:
        for parameters in ({"project": "one"}, {"source": "ai_chat"}, {"query": "words"},
                           [("days", 7), ("days", 90)]):
            assert client.get(path, params=parameters).status_code == 422
        assert client.get(path, params={"days": 14}).json() == RawContext(hub).coverage(days=14)


def test_full_mcp_rejects_inapplicable_filters_before_they_can_be_dropped(archive):
    hub, _ = archive

    async def check():
        server = build_mcp_server(hub, profile="full")

        async def call(**args):
            _, result = await server.call_tool("raw_context", args)
            return result

        # Includes explicit default values and misspellings. The framework
        # otherwise fills defaults and silently discards unknown arguments.
        for invalid in (
            {"action": "brief", "source": "ai_chat"},
            {"action": "brief", "session_id": "east"},
            {"action": "brief", "since_ms": 10},
            {"action": "snapshot", "days": 30},
            {"action": "timeline", "minutes": 240},
            {"action": "coverage", "since_ms": 0},
            {"action": "coverage", "session": "east"},
            {"action": "coverage", "projects": ["glass-house"]},
            {"action": "review_candidates", "source": "notes.manual"},
            {"action": "reviews", "days": 30},
            {"action": "expand", "raw_id": "ev_pane", "project": "paper-sails"},
            {"action": "around", "raw_id": "ev_pane", "until_ms": 10},
            {"action": "exchange", "raw_id": "ev_pane", "session_id": "north"},
            {"action": ["coverage"]},
            {"project_name": "paper-sails"},
        ):
            with pytest.raises(ToolError, match="filter") as failure:
                await server.call_tool("raw_context", invalid)
            assert "paper-sails" not in str(failure.value)

        snap = await call(action="snapshot", project="glass-house", source="ai_chat", session_id="east")
        assert {item["id"] for item in snap["items"]} == {
            "ev_pane", "ev_window", "ev_estimate", "ev_expired_window",
        }
        report = await call(action="coverage", days=7, project="glass-house", compact=True)
        assert sum(item["available"] for item in report["channels"]) == 4
        assert (await call(project="paper-sails"))["items"][0]["id"] == "ev_boat"

    asyncio.run(check())
