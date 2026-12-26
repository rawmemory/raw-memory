"""Local Agent admission is checked after waiting and before the first mutation."""

from __future__ import annotations

import asyncio
import io
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, redirect_stdout

import pytest

from context_hub import cli, mcp_server
from context_hub.agent_pause import PAUSE_SNAPSHOT_FILENAME
from context_hub.store import HubStore, HubStoreError


def _pause(root):
    (root / PAUSE_SNAPSHOT_FILENAME).write_text('{"paused":true}', encoding="utf-8")


def _while_blocked(root, monkeypatch, send):
    started = threading.Event()
    begin = HubStore._begin_with_retry

    def observed_begin(conn, **opts):
        # Observe SQLite itself starting the real writer. No sleeps or mocked SQL.
        conn.set_trace_callback(lambda sql: started.set() if sql == "BEGIN IMMEDIATE" else None)
        try:
            return begin(conn, **opts)
        finally:
            conn.set_trace_callback(None)

    monkeypatch.setattr(HubStore, "_begin_with_retry", staticmethod(observed_begin))
    with closing(sqlite3.connect(root / "hub.sqlite3")) as blocker, ThreadPoolExecutor(max_workers=1) as pool:
        blocker.execute("BEGIN IMMEDIATE")
        pending = pool.submit(send)
        try:
            assert started.wait(timeout=5)
            assert not pending.done()
            _pause(root)
        finally:
            blocker.rollback()
        return pending.result(timeout=8)


def _snapshot(root):
    with closing(sqlite3.connect(root / "hub.sqlite3")) as db:
        raw = db.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0]
        legacy = db.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
    cards = {f.relative_to(root): f.read_bytes() for f in (root / "memory").rglob("*.md")}
    archive = {f.relative_to(root): f.read_bytes() for f in (root / "raw").rglob("*.jsonl")}
    return raw, legacy, cards, archive


@pytest.mark.parametrize("markdown", [False, True], ids=["legacy", "markdown"])
@pytest.mark.parametrize("channel", ["cli", "lite", "compact", "full"])
@pytest.mark.parametrize("timing", ["paused", "waiting", "error", "busy", "admitted"])
def test_remember_pause_at_writer(tmp_path, monkeypatch, markdown, channel, timing):
    root = tmp_path / "library"
    with closing(HubStore(root, initialize_memory=markdown)) as store:
        store.remember_from_agent(title="Map", body="Keep the map.", source_quote="Keep the map.")
        assert store.markdown_authority is markdown
        before = _snapshot(root)
        server = mcp_server.build_mcp_server(store, profile=channel) if channel != "cli" else None

        def send():
            if server is None:
                output = io.StringIO()
                with redirect_stdout(output):
                    status = cli.main([
                        "--data-dir", str(root), "remember", "Directions",
                        "--body", "AsterMeadow", "--quote", "Remember AsterMeadow", "--json",
                    ])
                assert status == 0
                return json.loads(output.getvalue())
            payload = {
                "title": "Directions", "body": "AsterMeadow",
                "quote" if channel == "lite" else "source_quote": "Remember AsterMeadow",
            }
            tool = "record_memory" if channel == "full" else "remember"
            result = asyncio.run(server.call_tool(tool, payload))
            return result[-1] if isinstance(result, tuple) else result.structuredContent

        if timing == "paused":
            _pause(root)
            response = send()
        elif timing == "waiting":
            response = _while_blocked(root, monkeypatch, send)
        elif timing in {"error", "busy"}:
            def reject(*args, **kwargs):
                _pause(root)
                if timing == "busy":
                    raise sqlite3.OperationalError("AsterMeadow locked")
                raise HubStoreError("AsterMeadow rejected", 403)

            if markdown:
                monkeypatch.setattr("context_hub.md_memory_bridge.remember_to_markdown", reject)
            else:
                monkeypatch.setattr(HubStore, "remember_from_agent", reject)
            response = send()
        else:
            append = HubStore._append_raw_event

            def after_quote(self, event):
                append(self, event)
                if event["kind"] == "agent_memory_quote":
                    _pause(root)

            monkeypatch.setattr(HubStore, "_append_raw_event", after_quote)
            response = send()
        expected = {"paused": True, "items": []}
        if channel == "cli":
            expected["ok"] = True
        assert response == expected
        after = _snapshot(root)
        if timing != "admitted":
            assert after == before
        else:
            assert after[0] == before[0] + 1
            assert after[1] == before[1] + int(not markdown)
            assert any(b"AsterMeadow" in c for c in after[2].values()) is markdown
            assert any(b"AsterMeadow" in c for c in after[3].values())


@pytest.mark.parametrize("markdown", [False, True], ids=["legacy", "markdown"])
def test_pause_does_not_disable_onboarding_or_owner_memory(tmp_path, markdown):
    root = tmp_path / "library"
    with closing(HubStore(root, initialize_memory=markdown)) as store:
        _pause(root)
        seeded = store.remember_from_agent(
            title="Import", body="Keep notes.", source_quote="Keep notes.", author="onboarding:user",
        )
        saved = store.save_manual_memory({
            "title": "Manual", "body": "Keep field guides.", "kind": "manual",
            "evidence_ids": [seeded["auto_created_evidence_id"]],
        }, author="owner")
        assert saved["id"]
        raw, legacy, cards, _ = _snapshot(root)
        assert (raw, legacy) == (1, 0 if markdown else 2)
        assert any(b"Keep field guides." in c for c in cards.values()) is markdown


@pytest.mark.parametrize("markdown", [False, True], ids=["legacy", "markdown"])
def test_rest_memory_admission_and_owner(tmp_path, monkeypatch, markdown):
    from fastapi.testclient import TestClient

    from context_hub.api import create_app

    root = tmp_path / "library"
    with closing(HubStore(root, initialize_memory=markdown)) as store:
        seed = store.remember_from_agent(title="Map", body="Keep the map.", source_quote="Keep the map.")
    app = create_app(root, allow_loopback_owner=False)
    with TestClient(app) as web:
        def save(role):
            token = app.state.agent_token if role == "agent" else app.state.owner_token
            return web.post(
                "/api/v2/memories",
                json={
                    "title": "Directions", "body": "AsterMeadow", "kind": "manual",
                    "evidence_ids": [seed["auto_created_evidence_id"]],
                },
                headers={"Authorization": f"Bearer {token}"},
            )

        before = _snapshot(root)
        for failure in (HubStoreError("AsterMeadow rejected", 403), sqlite3.OperationalError("database is locked")):
            def reject(*args, exc=failure, **kwargs):
                _pause(root)
                raise exc

            with monkeypatch.context() as local:
                if markdown:
                    local.setattr("context_hub.md_memory_bridge.remember_to_markdown", reject)
                else:
                    local.setattr(HubStore, "save_manual_memory", reject)
                masked = save("agent")
            assert masked.status_code == 423
            assert masked.json() == {"detail": "Agent access is paused"}
            (root / PAUSE_SNAPSHOT_FILENAME).unlink()

        waiting = _while_blocked(root, monkeypatch, lambda: save("agent"))
        for denied in (waiting, save("agent")):
            assert denied.status_code == 423
            assert denied.json() == {"detail": "Agent access is paused"}
        assert _snapshot(root) == before
        assert save("owner").status_code == 201
        raw, legacy, cards, archive = _snapshot(root)
        assert raw == before[0] and archive == before[3]
        assert legacy == before[1] + int(not markdown)
        assert any(b"AsterMeadow" in c for c in cards.values()) is markdown


@pytest.mark.parametrize("snapshot", ['{"paused":true}', "{", '{"paused":false,"restore":[]}'])
@pytest.mark.parametrize("json_mode", [True, False])
def test_no_init_on_paused_cli_then_resume(tmp_path, capsys, snapshot, json_mode):
    root = tmp_path / "cold"
    root.mkdir()
    flag = root / PAUSE_SNAPSHOT_FILENAME
    flag.write_text(snapshot)
    args = [
        "--data-dir",
        str(root),
        "remember",
        "Caraway",
        "--body",
        "Bring the map.",
        "--quote",
        "Remember the map.",
    ]
    if json_mode:
        args.append("--json")
    assert cli.main(args) == 0
    out = capsys.readouterr()
    assert not out.err
    assert "Caraway" not in out.out and "map" not in out.out and "paused" in out.out
    if json_mode:
        assert json.loads(out.out) == {"ok": True, "paused": True, "items": []}
    assert not (root / "hub.sqlite3").exists() and not (root / "memory").exists()
    flag.unlink()
    assert cli.main(args) == 0
    out = capsys.readouterr()
    assert (
        not out.err
        and "Caraway" in out.out
        and not (json.loads(out.out).get("paused") if json_mode else "[paused]" in out.out)
    )
    raw, legacy, cards, archive = _snapshot(root)
    assert raw == 1 and legacy == 0 and any(b"Caraway" in b for b in cards.values()) and archive


@pytest.mark.parametrize("markdown", [False, True])
def test_rest_after_write(tmp_path, monkeypatch, markdown):
    from fastapi.testclient import TestClient

    from context_hub.api import create_app

    root = tmp_path / "hub"
    with closing(HubStore(root, initialize_memory=markdown)) as st:
        seed = st.remember_from_agent(title="Map", body="Keep the map.", source_quote="Keep the map.")
    app = create_app(root, allow_loopback_owner=False)
    orig = HubStore.batch_write

    @contextmanager
    def pause_after(self):
        with orig(self) as val:
            yield val
        _pause(root)

    with TestClient(app) as client, monkeypatch.context() as local:
        local.setattr(HubStore, "batch_write", pause_after)
        before = _snapshot(root)
        result = client.post(
            "/api/v2/memories",
            json={
                "title": "Directions",
                "body": "FlaxRiver",
                "kind": "manual",
                "evidence_ids": [seed["auto_created_evidence_id"]],
            },
            headers={"Authorization": "Bearer " + app.state.agent_token},
        )
        assert result.status_code == 201
        assert result.json() == {"paused": True, "items": []}
        after = _snapshot(root)
        assert after[0] == before[0] and after[1] == before[1] + int(not markdown)
        assert any(b"FlaxRiver" in c for c in after[2].values()) is markdown
        assert after[3] == before[3]


@pytest.mark.parametrize("markdown", [False, True], ids=["legacy", "markdown"])
@pytest.mark.parametrize("profile", ["compact", "full"])
@pytest.mark.parametrize("identifier", ["evidence@example.invalid", "missing-example-identifier"])
def test_remember_error_does_not_echo_replacement_id(tmp_path, markdown, profile, identifier):
    from mcp.server.fastmcp.exceptions import ToolError

    root = tmp_path / "library"
    with closing(HubStore(root, initialize_memory=markdown)) as store:
        store.remember_from_agent(title="Map", body="Keep the map.", source_quote="Keep the map.")
        assert store.markdown_authority is markdown
        server = mcp_server.build_mcp_server(store, profile=profile)
        before = _snapshot(root)
        with pytest.raises(ToolError, match="replace") as captured:
            tool = "record_memory" if profile == "full" else "remember"
            asyncio.run(server.call_tool(tool, {
                "title": "Route", "body": "Use the north route.", "source_quote": "Use the north route.",
                "replace_memory_id": identifier,
            }))
        assert identifier not in str(captured.value)
        assert _snapshot(root) == before
