"""Public-interface acceptance for a file-backed library.

Only the conversation files and the loopback model response are synthetic.
Use the installed collectors, a scheduled Dream, a long-lived stdio MCP client,
and new CLI processes against the same isolated Hub. No provider keys required.
"""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from context_hub.api import create_app

PROJECT = "orchard"
QUERY = "OrchardRelease"
CHECK = "AmberBasil"
KEEP = "IndigoPine"
PRIVATE = "CeriseShield"
ORIGINAL = f"For {QUERY}, always verify the signed archive against plan {CHECK} before shipping."
SECOND = f"For {QUERY}, keep the acceptance receipt in {KEEP} when the review passes."
AUTO = f"{QUERY} archive policy"
DECISION = f"{QUERY} release gate"
MANUAL = f"{QUERY} receipt location"
COMBINED = f"{QUERY} signoff checklist"


def _rollout(directory, number, at, text, *, identified=True):
    session = f"c0ffeeaa-1111-2222-3333-{number:012d}"
    path = directory / f"rollout-{session}.jsonl"
    messages = [
        ("session_meta", {"id": session, **({"source": "cli"} if identified else {})}),
        ("event_msg", {"type": "user_message", "message": text}),
        ("event_msg", {"type": "agent_message", "message": "I will check the review procedure."}),
    ]
    path.write_text("".join(
        json.dumps({"timestamp": at + i, "type": kind, "payload": body}) + "\n"
        for i, (kind, body) in enumerate(messages)
    ))
    return path


@contextmanager
def _model(event):
    """Reply only to a prompt that actually contains the public source and its IDs."""
    posted = []
    raw, ep = event["id"], event["episode_id"]

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            prompt = request["messages"][-1]["content"]
            posted.append(prompt)
            if (self.path != "/v1/chat/completions" or request["model"] != "acceptance"
                    or self.headers.get("Authorization") or PRIVATE in prompt
                    or not all(s in prompt for s in (raw, ep, ORIGINAL))):
                self.send_error(400)
                return
            proof = {"project": PROJECT, "evidence_ids": [raw]}
            result = {
                "summary": f"{CHECK} signed archive review",
                "episodes": [{
                    **proof, "episode_id": ep, "title": QUERY,
                    "summary": f"Verify the signed archive using {CHECK}.",
                }],
                "decisions": [{
                    **proof, "topic": DECISION, "statement": f"Compare the signed archive with {CHECK}.",
                }],
                "memories": [{
                    **proof, "kind": "workflow", "scope": "project", "title": AUTO,
                    "body": f"Use {CHECK} to verify the signed archive.",
                }],
            }
            body = json.dumps({"choices": [{"message": {"content": json.dumps(result)}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1"
        finally:
            server.shutdown()
            worker.join(timeout=2)
    assert len(posted) == 1 and PRIVATE not in posted[0]


@pytest.fixture
def library(tmp_path, monkeypatch):
    data = tmp_path / "hub"
    binaries = Path(sys.executable).parent
    env = {
        "PATH": str(binaries) + os.pathsep + os.defpath,
        "HOME": str(tmp_path), "CODEX_HOME": str(tmp_path / "codex"),
        "CONTEXT_HUB_DATA_DIR": str(data), "LANG": "en_US.UTF-8",
        "PYTHONUTF8": "1", "NO_PROXY": "*", "TMPDIR": str(tmp_path),
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.chdir(tmp_path)
    app = create_app(data, allow_loopback_owner=False)
    owner = {"Authorization": "Bearer " + app.state.owner_token}
    agent = {"Authorization": "Bearer " + app.state.agent_token}
    server = StdioServerParameters(
        command=str(binaries / "raw-memory"), args=["--data-dir", str(data), "mcp"],
        env=env, cwd=tmp_path,
    )

    def cli(*args, collector=False, allowed=(0,)):
        exe = binaries / ("raw-collectors" if collector else "raw-memory")
        result = subprocess.run(
            [exe, "--data-dir", data, *args], stdin=subprocess.DEVNULL, text=True, capture_output=True,
            env=env, cwd=tmp_path, timeout=30,
        )
        assert result.returncode in allowed, (result.returncode, result.stdout, result.stderr)
        return json.loads(result.stdout)

    with closing(app.state.store), TestClient(app, headers=owner) as client:
        assert (data / "memory" / "MEMORY.md").is_file()
        yield data, client, agent, cli, server


def _capture(data, client, agent, cli, *, identified=True):
    now = int(time.time() * 1000)
    at = now - 30 * 60_000
    files = (
        _rollout(data.parent, 1, at, ORIGINAL, identified=identified),
        _rollout(data.parent, 2, at - 3_600_000, SECOND),
    )
    args = ("import-chat", "--source", "codex", "--project", PROJECT, *files)
    assert cli(*args, collector=True)["created"] == 4
    duplicate = cli(*args, collector=True)
    assert duplicate["existing"] == 4 and duplicate["created"] == duplicate["errors"] == 0
    stamp = datetime.datetime.fromtimestamp(at / 1000).strftime("%Y-%m-%d %H:%M")
    chat = cli("paste-chat", "--project", PROJECT, "--text",
               f"[{stamp}] Ada: {QUERY} private {PRIVATE}", collector=True)
    assert chat["created"] == 1 and chat["device_bound"] is True

    all_events = client.get("/api/v2/events").json()["items"]
    assert len(all_events) == 5
    by_body = {e["content"]["text"]: e for e in all_events}
    first, second = by_body[ORIGINAL], by_body[SECOND]
    assert first["actor"] == ("self" if identified else "unknown")
    assert second["actor"] == "self"
    assert first["t_start"] == at + 1 and first["project"] == second["project"] == PROJECT
    assert first["context"]["session_id"] != second["context"]["session_id"]
    assert first["episode_id"] != second["episode_id"]
    assert first["provenance"]["connector"] == "chat-history/codex"
    assert first["locator"].startswith("codex://")
    hidden = next(e for e in all_events if e["source"] == "wechat")
    assert hidden["privacy"]["tier"] == "shareable" and hidden["privacy"]["device_bound"]
    assert PRIVATE in client.get(f"/api/v2/events/{hidden['id']}", headers=agent).text
    # Simulate the historical restriction retained on upgrade. It continues
    # to suppress the record and any derivative in every interface below.
    assert client.patch(f"/api/v2/events/{hidden['id']}/privacy", json={"tier": "local_only"}).is_success
    assert client.get(f"/api/v2/events/{hidden['id']}", headers=agent).status_code == 404
    public = client.get("/api/v2/events", headers=agent).json()["items"]
    assert len(public) == 4 and PRIVATE not in str(public)
    archived = [
        json.loads(line) for path in (data / "raw").rglob("*.jsonl")
        for line in path.read_text().splitlines()
    ]
    raw = [e for e in archived if "source" in e]
    assert len(raw) == 5 and {e["id"] for e in raw} == {e["id"] for e in all_events}
    assert len(archived) == 6
    assert any(e["id"] == hidden["id"] and e.get("tier") == "local_only" for e in archived)
    return first, second, hidden["id"], args


def _check_files(data, pack, expected):
    assert PRIVATE not in str(pack)
    manifest = json.loads((data / "memory" / ".raw-memory-manifest.json").read_text())
    cards = {item["title"]: item for item in pack["markdown_memory"]["cards"]}
    assert set(cards) == expected.keys()
    for title, refs in expected.items():
        item = cards[title]
        assert item["project"] == PROJECT and set(item["evidence_ids"]) == refs
        path = (data / "memory" / item["rel_path"]).resolve()
        assert path.is_relative_to((data / "memory").resolve())
        content = path.read_text()
        entry = manifest["entries"][item["rel_path"]]
        assert entry["id"] == item["id"] and set(entry["evidence_ids"]) == refs
        assert entry["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
        assert title in content and item["body"] in content and not any(x in content for x in refs)
        assert PRIVATE not in content
    return {title: item["id"] for title, item in cards.items()}


def _check_source(expanded, event):
    assert expanded["storage"] == "markdown-first" and PRIVATE not in str(expanded)
    record = next(x["record"] for x in expanded["evidence"] if x["record"]["id"] == event["id"])
    for name in ("body_text", "t_start", "source", "project", "locator"):
        assert record[name] == event[name]


async def _exercise(library):
    data, client, agent, cli, server = library
    first, second, hidden_id, replay = _capture(data, client, agent, cli)
    raw, other = first["id"], second["id"]

    with _model(first) as endpoint:
        cli("dream", "config", "--openai-base-url", endpoint, "--openai-model", "acceptance")
        run = cli("dream", "run", "--runner", "openai_compat", "--trigger", "scheduled", "--force")
        assert run["status"] == "succeeded" and run["run"]["runner_kind"] == "openai_compat"
        assert run["run"]["memories_added"] == run["run"]["decisions_added"] == 1
    manual = cli("remember", MANUAL, "--body", f"File acceptance receipts in {KEEP}.",
                 "--project", PROJECT, "--evidence-id", other, "--json")
    assert manual["storage"] == "markdown-first" and manual["memory"]["evidence_ids"] == [other]

    query = ("recall", QUERY, "--project", PROJECT, "--budget", "2500", "--json")
    async with stdio_client(server) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()

        async def invoke(name, **arguments):
            result = await session.call_tool(name, arguments)
            assert PRIVATE not in str(result)
            assert not result.isError, result.content
            return result.structuredContent

        async def recall():
            return await invoke("recall_memory", query=QUERY, project=PROJECT, max_tokens=2500)

        for tool, inputs in (
            ("expand_evidence", {"id": hidden_id}),
            ("remember", {"title": "Blocked claim", "body": "Do not publish.", "evidence_ids": [raw, hidden_id]}),
        ):
            denied = await session.call_tool(tool, inputs)
            assert denied.isError and PRIVATE not in str(denied)
        combined = await invoke(
            "remember", title=COMBINED, body=f"Check {CHECK}, then file the receipt in {KEEP}.",
            project=PROJECT, evidence_ids=[raw, other],
        )
        assert combined["storage"] == "markdown-first"
        expected = {AUTO: {raw}, DECISION: {raw}, MANUAL: {other}, COMBINED: {raw, other}}
        ids = _check_files(data, await recall(), expected)
        assert ids == _check_files(data, cli(*query), expected)
        assert ids[MANUAL] == manual["memory"]["id"] and ids[COMBINED] == combined["memory"]["id"]
        for name in (AUTO, DECISION, MANUAL, COMBINED):
            card = await invoke("expand_evidence", id=ids[name])
            assert set(card["evidence_ids"]) == expected[name]
            for event in (first, second):
                if event["id"] in expected[name]:
                    _check_source(card, event)
        _check_source(cli("expand", ids[AUTO], "--json"), first)

        # Keep the same MCP process alive for the withdrawal and permission change.
        path = f"/api/v2/events/{raw}"
        assert client.delete(path, headers=agent).status_code == 403
        assert client.delete(path).json()["deleted"]
        result = cli(*replay, collector=True)
        assert result["deleted_skipped"] == 1 and result["existing"] == 3 and result["created"] == 0
        for pack in (await recall(), cli(*query)):
            assert CHECK not in str(pack)
            assert _check_files(data, pack, {MANUAL: {other}}) == {MANUAL: ids[MANUAL]}
        for item in (raw, ids[AUTO], ids[DECISION], ids[COMBINED]):
            absent = await session.call_tool("expand_evidence", {"id": item})
            assert CHECK not in str(absent) and PRIVATE not in str(absent)
            if not absent.isError:
                tombstone = absent.structuredContent
                assert tombstone["record"]["status"] == "retracted"
                # A separate still-public premise may remain linked.
                assert raw not in str(tombstone)
                assert set(tombstone["evidence_ids"]) <= {other}
        assert client.patch(f"/api/v2/events/{other}/privacy", json={"tier": "local_only"}).is_success
        for pack in (await recall(), cli(*query), cli("expand", ids[MANUAL], "--json", allowed=(0, 1, 2))):
            assert not any(word in str(pack) for word in (CHECK, KEEP, PRIVATE))
        assert (await session.call_tool("expand_evidence", {"id": other})).isError

    # A legacy database may not even have these tables. Where present, they
    # must stay empty. Every positive assertion above required real files.
    db = (data / "hub.sqlite3").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(db, uri=True)) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        for name in {"memories", "decisions", "user_profiles", "project_profiles"} & tables:
            assert not conn.execute(f"SELECT 1 FROM {name} LIMIT 1").fetchone()
    assert not (data / "markdown").exists()
    history = cli("dream", "history")
    assert not any(word in str(history) for word in (CHECK, KEEP, PRIVATE))
    for file in (data / "dream_runs").rglob("*"):
        if file.is_file():
            assert not file.stat().st_mode & 0o077
            assert not any(word in file.read_text() for word in (CHECK, KEEP, PRIVATE))


def test_capture_to_agent_then_withdrawal(library):
    asyncio.run(asyncio.wait_for(_exercise(library), timeout=90))


def test_unidentified_session_is_archived_without_attributing_a_decision(library):
    """Identical words without a trusted session source cannot establish adoption."""
    data, client, agent, cli, _ = library
    first, *_ = _capture(data, client, agent, cli, identified=False)
    with _model(first) as endpoint:
        cli("dream", "config", "--openai-base-url", endpoint, "--openai-model", "acceptance")
        run = cli("dream", "run", "--runner", "openai_compat", "--trigger", "scheduled", "--force")
        assert run["status"] == "succeeded"
        assert run["run"]["decisions_added"] == run["run"]["memories_added"] == 0
    pack = cli("recall", QUERY, "--project", PROJECT, "--budget", "2500", "--json")
    assert DECISION not in str(pack) and AUTO not in str(pack)
    assert ORIGINAL in client.get(f"/api/v2/events/{first['id']}", headers=agent).text
