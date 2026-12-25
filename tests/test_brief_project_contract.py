"""An omitted brief filter and an invalid explicit filter are different requests."""

import asyncio
from contextlib import closing

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from context_hub.brief_mcp import build_brief_server
from context_hub.models import now_ms
from context_hub.store import HubStore


def test_published_brief_defaults_work_without_silently_broadening_a_filter(tmp_path):
    async def run(store):
        server = build_brief_server(store)
        (schema,) = [t.inputSchema for t in await server.list_tools() if t.name == "get_brief"]
        properties = schema["properties"]
        defaults = {k: v["default"] for k, v in properties.items() if "default" in v}
        result = await server.call_tool("get_brief", defaults)
        assert len(result.structuredContent["items"]) == 2
        assert "project" not in defaults and "project" not in schema.get("required", [])
        assert properties["project"]["pattern"] == r"\S"
        for project in ("---", "...", "/"):
            scoped = await server.call_tool("get_brief", {"project": project})
            assert not scoped.structuredContent["items"]
        for invalid in ("", "  ", None):
            scoped = await server.call_tool("get_brief", {"project": "paper-kites"})
            (row,) = scoped.structuredContent["items"]
            assert row["project"] == "paper-kites"
            with pytest.raises(ToolError):
                await server.call_tool("get_brief", {"project": invalid})
            with pytest.raises(ToolError, match="Refresh"):
                await server.call_tool("expand_evidence", {"id": row["id"], "stamp": row["stamp"]})

    with closing(HubStore(tmp_path)) as store:
        at = now_ms() + 3_600_000
        for i, project in enumerate(("paper-kites", "water-lilies")):
            store.ingest_event({
                "id": f"ev_project{i}", "source": "calendar.local", "kind": "calendar_event",
                "actor": "owner", "project": project, "t_start": at, "valid_until": at + 3_600_000,
                "privacy": {"tier": "shareable"}, "content": {"title": project, "text": project},
                "provenance": {"connector": "fixture", "source_id": project},
            })
        asyncio.run(run(store))
