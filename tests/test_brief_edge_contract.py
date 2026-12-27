"""Cross-runtime bridge contract on synthetic records, with all transport intercepted."""
from __future__ import annotations

import json
import shutil
import subprocess
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from context_hub.models import now_ms
from context_hub.remote_mcp import RemoteMCPGrantStore, create_remote_mcp_app
from context_hub.store import HubStore

EDGE = Path(__file__).resolve().parents[1] / "packages" / "remote-mcp-edge"
_RUNNER = """
import {readFileSync} from "node:fs";
import {handleMcpRpcMessage, TOOL_DEFINITIONS} from "./src/mcp.js";
const test = JSON.parse(readFileSync(0, "utf8"));
let sent;
const workspaceStub = {fetch(target) {
  if (target !== "https://do.internal/bridge/get") throw new Error("unexpected cloud call");
  return Response.json({bridge_url: "https://bridge.example.test/mcp", bridge_token: "fixture"});
}};
globalThis.fetch = async (target, options) => {
  if (target !== "https://bridge.example.test/mcp" || options.redirect !== "error") throw new Error();
  sent = JSON.parse(options.body);
  return Response.json(test.body, {status: test.code});
};
const {result} = await handleMcpRpcMessage(
  {jsonrpc:"2.0", id:1, method:"tools/call", params:test.params},
  {workspaceStub, scopes:["memories:read"], origin:"https://reader.example.test"}
);
const tool = TOOL_DEFINITIONS.find((d) => d.name === test.params.name);
console.log(JSON.stringify({result, sent, tool}));
"""


def _edge(name, arguments, expected, client, bearer):
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": expected}}
    response = client.post("/mcp", headers={"Authorization": "Bearer " + bearer}, json=request)
    sample = json.dumps({
        "params": {"name": name, "arguments": arguments}, "body": response.json(), "code": response.status_code,
    })
    # Only the fixture response is passed to the worker. No grant is provided to the subprocess.
    child = subprocess.run(
        ["node", "--input-type=module", "-e", _RUNNER], input=sample, text=True, cwd=EDGE,
        capture_output=True, timeout=15, check=True,
    )
    result = json.loads(child.stdout)
    assert result["sent"] == request
    for key in ("inputSchema", "outputSchema"):
        Draft202012Validator.check_schema(result["tool"][key])
    Draft202012Validator(result["tool"]["inputSchema"]).validate(arguments)
    if not result["result"].get("isError"):
        Draft202012Validator(result["tool"]["outputSchema"]).validate(result["result"]["structuredContent"])
    return result["result"]


@pytest.fixture(autouse=True, scope="module")
def _worker_runtime():
    if not shutil.which("node"):
        pytest.skip("Node required for the edge worker")
    major = int(subprocess.check_output(["node", "-p", "process.versions.node.split('.')[0]"], timeout=10))
    if major < 20:
        pytest.skip("Node 20 or later is required by the worker tests")


def test_edge_read_only_node_contract():
    subprocess.run(["node", "--test", "test/brief.test.mjs"], cwd=EDGE, check=True, timeout=30)


def test_authorized_local_response_roundtrips_through_edge(tmp_path):
    root = tmp_path / "data"
    now = now_ms()
    with closing(HubStore(root)) as hub:
        def put(i, title):
            # Replay records from before device-scoped calendar capture was introduced.
            hub.ingest_event({
                "id": "ev_row" + str(i), "source": "calendar.local", "kind": "calendar_event",
                "actor": "owner", "project": "other" if i == 4 else "orchard",
                "t_start": now + 60_000 * (30 + i), "t_end": now + 3_600_000,
                "valid_until": now + 8_000_000, "context": {"status": "confirmed"},
                "privacy": {"tier": {2: "local_only", 3: "redacted"}.get(i, "shareable")},
                "content": {"title": title, "text": "Design facts " * 50 + title},
                "provenance": {"connector": "fixture", "source_id": str(i)},
            }, write_l0=False)
        for i, title in enumerate(["Layout review", "Proofs", "Private test", "Masked test", "Other project"]):
            put(i, title)
        app = create_remote_mcp_app(root, public_base_url_getter=lambda: "https://bridge.example.test")
        grants = RemoteMCPGrantStore(root)
        token, grant = grants.create_static_grant(label="Fixture", client_preset="custom", scopes=["memories:read"])
        args = {"scope": "brief", "project": "orchard", "max_tokens": 1000}
        with TestClient(app) as client:
            def read():
                return _edge("recall_memory", args, args, client, token)

            result = read()
            items = result["structuredContent"]["items"]
            assert [item["id"] for item in items] == ["ev_row0", "ev_row1"]
            assert items[0]["overlaps"] == ["ev_row1"]
            assert all(s not in json.dumps(result) for s in ("Private test", "Masked test", "Other project"))
            item = items[0]
            assert item["stamp"] in result["content"][0]["text"]

            def page(offset=0):
                req = {"record_id": item["id"], "stamp": item["stamp"], "offset": offset, "limit": 200}
                local = {"id": req["record_id"], "stamp": req["stamp"], "offset": offset, "limit": 200}
                return _edge("expand_evidence", req, local, client, token)

            first = page()["structuredContent"]
            assert first["next_offset"] == 200 and first["evidence"]["quote"].startswith("Design facts")
            assert page(200)["structuredContent"]["next_offset"] == 400
            assert "actor_ref" not in json.dumps(first)
            pause = root / "agent_pause_snapshot.json"
            pause.write_text('{"paused":true}')
            assert read()["isError"] and page(400)["isError"]
            pause.unlink()
            put(0, "Correction")
            assert page(200)["isError"]
            item = read()["structuredContent"]["items"][0]
            assert item["title"] == "Correction"
            hub.update_raw_privacy("ev_row0", "local_only")
            assert page()["isError"]
            # The bridge must be able to verify explicit project membership for
            # the short owner quote as well as for calendar and work records.
            hub.ingest_event({
                "id": "ev_note", "source": "ai_chat", "kind": "chat_turn", "actor": "self",
                "project": "orchard", "privacy": {"tier": "shareable"}, "t_start": now - 4000,
                "context": {"role": "user", "session_id": "sample", "origin": "user"},
                "content": {"text": "我来提交纸鸢的最终稿。"},
                "provenance": {"connector": "fixture", "source_id": "note"},
            })
            owner, = [
                row for row in read()["structuredContent"]["items"] if row["type"] == "check_with_owner"
            ]
            assert owner["project"] == "orchard" and owner["id"] == "ev_note"
            # Minute-only timestamps can turn a short real meeting into an
            # invalid zero-length one, causing rejection of the entire brief.
            start = (now // 60_000 + 90) * 60_000 + 14_250
            for i in (0, 1):
                hub.ingest_event({
                    "id": "ev_quick" + str(i), "source": "calendar.local", "kind": "calendar_event",
                    "actor": "owner", "project": "orchard",
                    "t_start": start + i * 10_000, "t_end": start + 10_500 + i * 10_000,
                    "valid_until": now + 8_000_000, "context": {"status": "confirmed"},
                    "privacy": {"tier": "shareable"},
                    "content": {"title": "Check " + str(i), "text": "Materials"},
                    "provenance": {"connector": "fixture", "source_id": "quick" + str(i)},
                }, write_l0=False)
            args["max_tokens"] = 4000
            brief = read()
            quick = [r for r in brief["structuredContent"]["items"] if r["id"].startswith("ev_quick")]
            assert len(quick) == 2 and quick[0]["overlaps"] == ["ev_quick1"]
            assert "14.250" in quick[0]["at"] and "24.750" in quick[0]["until"]
            assert grants.revoke_grant(grant["id"])
            assert read()["isError"]
