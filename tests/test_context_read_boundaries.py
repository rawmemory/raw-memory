"""Invalid scoped reads must never fall back to an unrestricted request."""
import asyncio
import re
from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from mcp.server.fastmcp.exceptions import ToolError

from context_eval.workbench import create_workbench_app
from context_hub.agent_pause import PAUSE_SNAPSHOT_FILENAME
from context_hub.api import create_app
from context_hub.context_stream import RawContext
from context_hub.mcp_server import build_mcp_server
from context_hub.models import now_ms
from context_hub.store import HubStore


@pytest.fixture
def hub(tmp_path):
    now = now_ms()
    with closing(HubStore(tmp_path / "sample")) as store:
        for i, project in enumerate(("garden", "studio")):
            store.ingest_event({
                "id": f"ev_slot{i}", "source": "calendar.local", "kind": "calendar_event",
                "actor": "owner", "project": project, "privacy": {"tier": "shareable"},
                "t_start": now + (i + 1) * 60_000, "t_end": now + (i + 2) * 60_000,
                "valid_until": now + 86_400_000, "context": {"state": "confirmed"},
                "content": {"title": project, "text": "Planning " + project},
                "provenance": {"source_id": f"invitation{i}", "connector": "fixture"},
            })
        yield store


@pytest.mark.parametrize("invalid", [
    {"projects": ["studio"]}, {"source": "studio"}, {"project": ["studio"]},
    {"project": ""}, {"project": None}, {"budget": "studio"}, {"budget": 199},
    {"budget": 4001}, {"budget": True},
])
def test_invalid_refresh_revokes_both_kinds_of_pin_before_validation(hub, invalid):
    async def check():
        server = build_mcp_server(hub, profile="brief")
        brief = await server.call_tool("get_brief", {"project": "garden"})
        row, = brief.structuredContent["items"]
        full = {"id": row["id"], "stamp": row["stamp"]}
        alias = re.search(r"id=(\S+) stamp=(\S+)", brief.content[0].text)
        short = {"id": alias[1], "stamp": alias[2]}
        with pytest.raises(ToolError) as err:
            await server.call_tool("get_brief", invalid)
        assert "studio" not in str(err.value)
        for pin in (full, short):
            with pytest.raises(ToolError, match="Refresh"):
                await server.call_tool("expand_evidence", pin)
        renewed = await server.call_tool("get_brief", {})
        assert len(renewed.structuredContent["items"]) == 2
        with pytest.raises(ToolError):
            await server.call_tool("expand_evidence", {**full, "project": "studio"})
        _, page = await server.call_tool("expand_evidence", full)
        assert page["text"] == "Planning garden"

    asyncio.run(check())


def test_compact_profile_rejects_unknown_brief_arguments(hub):
    async def check():
        client = build_mcp_server(hub, profile="compact")
        with pytest.raises(ToolError, match="filter"):
            await client.call_tool("recall_memory", {"scope": "brief", "projects": ["garden"]})
        reply = await client.call_tool("recall_memory", {"scope": "brief", "project": "garden"})
        slot, = reply.structuredContent["items"]
        pin = {"id": slot["id"], "stamp": slot["stamp"]}
        with pytest.raises(ToolError, match="filter"):
            await client.call_tool("expand_evidence", {**pin, "project": "studio"})
        for invalid in ({"project": "studio"}, {"context_afters": 0, "stamp": None}):
            with pytest.raises(ToolError, match="filter"):
                await client.call_tool("expand_evidence", {"id": pin["id"], **invalid})
        _, detail = await client.call_tool("expand_evidence", pin)
        assert detail["text"] == "Planning garden"

    asyncio.run(check())


def test_hub_context_rejects_duplicate_unknown_or_misplaced_filters(hub):
    app = create_app(hub.data_dir, allow_loopback_owner=False)
    uri = "/api/v2/context/"
    headers = {"Authorization": "Bearer " + app.state.agent_token}
    with TestClient(app, headers=headers) as client:
        item, = client.get(uri + "timeline", params={"project": "garden"}).json()["items"]
        stamp = item["stamp"]
        assert client.get(uri + "evidence/ev_slot0", params={"stamp": stamp}).json()["text"] == "Planning garden"
        for resource, params in (
            ("timeline", [("project", "studio"), ("project", "garden")]),
            ("timeline", {"projects": "studio"}),
            ("timeline", {"days": 7}),
            ("timeline", {"cursor": ""}),
            ("timeline", [("limit", 1), ("limit", 2)]),
            ("evidence/ev_slot0", {"project": "studio", "stamp": stamp}),
            ("around/ev_slot0", {"project": "studio", "stamp": stamp}),
            ("exchange/ev_slot0", [("stamp", "studio"), ("stamp", stamp)]),
        ):
            res = client.get(uri + resource, params=params)
            assert res.status_code == 422
            assert "studio" not in res.text and "garden" not in res.text


def test_workbench_rejects_conflicting_or_misspelled_brief_filters(hub):
    app = create_workbench_app(hub.data_dir, enable_plugin_scheduler=False)
    base = "http://127.0.0.1:8765"
    headers = {"Origin": base, "X-Raw-Memory-Workbench": "todos"}
    uri = "/api/todos/"
    with TestClient(app, base_url=base, headers=headers) as client:
        body = {"project": "garden"}
        item, = client.get(uri + "brief", params=body).json()["items"]
        assert item["id"] == "ev_slot0"
        for params in ({"projects": "studio"}, [("project", "studio"), ("project", "garden")]):
            assert client.get(uri + "brief", params=params).status_code == 422
        for resource in ("batches", "leads", "leads/demo", "demo", "demo/targets"):
            assert client.get(uri + resource, params={"project": "studio"}).status_code == 422
        for query in ("paired=true&nearby=true", "offset=1&nearby=true", "stamp=x", "query=x"):
            path = uri + "demo/evidence?handle=demo&stamp=test&" + query
            assert client.get(path).status_code == 422
        pin = {"id": item["id"], "stamp": item["stamp"]}
        for endpoint, data in (("brief", body), ("brief/read", pin), ("reviews", {}), ("coverage", body)):
            res = client.post(uri + endpoint, json=data, params={"project": "studio"})
            assert res.status_code == 422 and "garden" not in res.text


def test_paused_agent_context_withholds_results_before_and_after_read(hub, monkeypatch):
    app = create_app(hub.data_dir, allow_loopback_owner=False)
    uri = "/api/v2/context/"
    agent = {"Authorization": "Bearer " + app.state.agent_token}
    owner = {"Authorization": "Bearer " + app.state.owner_token}
    path = hub.data_dir / PAUSE_SNAPSHOT_FILENAME
    with TestClient(app, headers=agent) as client:
        original = RawContext.page

        def pause(stream, *args, **kwargs):
            page = original(stream, *args, **kwargs)
            path.write_text('{"paused":true}')
            return page

        empty = {"paused": True, "items": []}
        with monkeypatch.context() as patch:
            patch.setattr(RawContext, "page", pause)
            assert client.get(uri + "timeline").json() == empty
        path.write_text("{")
        for suffix in ("timeline", "coverage", "evidence/ev_slot0", "exchange/ev_slot0?stamp=x",
                       "around/ev_slot0?stamp=x"):
            assert client.get(uri + suffix).json() == empty
        assert len(client.get(uri + "timeline", headers=owner).json()["items"]) == 2
        path.unlink()
        assert len(client.get(uri + "timeline").json()["items"]) == 2


def test_paused_expansion_retires_the_whole_brief(hub):
    async def check():
        server = build_mcp_server(hub, profile="brief")
        brief = await server.call_tool("get_brief", {})
        first, second = ({"id": row["id"], "stamp": row["stamp"]} for row in brief.structuredContent["items"])
        path = hub.data_dir / PAUSE_SNAPSHOT_FILENAME
        path.write_text('{"paused":true}')
        with pytest.raises(ToolError):
            await server.call_tool("expand_evidence", first)
        path.unlink()
        with pytest.raises(ToolError, match="Refresh"):
            await server.call_tool("expand_evidence", second)
        await server.call_tool("get_brief", {})
        _, detail = await server.call_tool("expand_evidence", second)
        assert detail["text"] == "Planning studio"

    asyncio.run(check())


@pytest.mark.parametrize("field", ["source", "session_id", "cursor"])
def test_explicit_blank_timeline_filters_cannot_start_a_new_inventory(hub, field):
    async def check():
        client = build_mcp_server(hub, profile="full")
        with pytest.raises(ToolError):
            await client.call_tool("raw_context", {"action": "timeline", field: ""})

    asyncio.run(check())
