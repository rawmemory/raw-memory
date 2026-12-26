"""An unavailable Markdown library must never turn a retired SQL copy back on."""

from __future__ import annotations

import asyncio
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from mcp.server.fastmcp.exceptions import ToolError

from context_eval.workbench import create_workbench_app
from context_hub import cli, mcp_server
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.store import HubStore

BASE = "/api/v2/md-memory"
QUERY = "RiverFolio"
RETIRED = "AmberLantern"
VISIBLE = "CobaltWillow"


def _workbench(root: Path) -> TestClient:
    app = create_workbench_app(root, enable_plugin_scheduler=False, allow_collector_probes=False)
    return TestClient(app, base_url="http://127.0.0.1:8765")


@pytest.fixture
def migrated(tmp_path, monkeypatch):
    for key in ("HOME", "USERPROFILE", "CFFIXED_USER_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    root = tmp_path / "library"
    monkeypatch.setenv("CONTEXT_HUB_DATA_DIR", str(root))
    with closing(HubStore(root)) as legacy:
        assert not legacy.markdown_authority
        # The canaries occur only in the cards. Continued access to the original
        # notes is legitimate and must not be mistaken for stale SQL recall.
        retired = legacy.remember_from_agent(
            title=f"{QUERY} review",
            body=f"Verify the archive against {RETIRED}.",
            source_quote=f"{QUERY} reviewed the archive.",
        )["memory"]["id"]
        legacy.remember_from_agent(
            title=f"{QUERY} filing",
            body=f"Keep the final receipt in {VISIBLE}.",
            source_quote=f"{QUERY} filed a second receipt.",
        )
    with _workbench(root) as client:
        assert client.get(BASE + "/index").json()["migration_available"]
        preview = client.post(BASE + "/migration/preview").json()
        response = client.post(
            BASE + "/migration/confirm",
            json={"confirm": True, "preview_id": preview["preview_id"]},
        )
        assert response.status_code == 200 and response.json()["enabled"]
        card = MarkdownMemoryStore(root / "memory").get_card(retired)
        assert card and RETIRED in card.body
        yield root, client, card


def _check_unavailable(client, card):
    for endpoint in ("/status", "/index"):
        response = client.get(BASE + endpoint)
        assert response.status_code == 200
        data = response.json()
        assert data["enabled"] is True and data["unavailable"] is True
        assert data["reason"] == "memory_unavailable" and data["migration_available"] is False
        assert RETIRED not in response.text and VISIBLE not in response.text
        if endpoint == "/index":
            assert not any(data["groups"].values()) and not any(data["counts"].values())
        else:
            assert not any(data[k] for k in ("active_cards", "archived_cards", "pending_review"))
    assert client.get(BASE + "/cards").status_code == 409
    assert client.get(BASE + "/card", params={"path": card.rel_path}).status_code == 409
    assert client.post(BASE + "/reindex").status_code == 409
    assert client.post(BASE + "/migration/preview").status_code == 409
    atlas = client.get("/api/memory/atlas")
    assert atlas.status_code in (200, 409, 503)
    assert RETIRED not in atlas.text and VISIBLE not in atlas.text


def test_workbench_keeps_ownership_when_the_directory_is_unavailable(migrated):
    root, client, card = migrated
    folder, offline = root / "memory", root / "offline"
    folder.rename(offline)
    _check_unavailable(client, card)
    # Exercise cold startup as well as an existing Workbench session. Neither
    # probing nor a failed write may initialize an empty replacement library.
    with _workbench(root) as restarted:
        _check_unavailable(restarted, card)
    assert not folder.exists()
    offline.rename(folder)
    restored = client.get(BASE + "/index").json()
    assert restored["enabled"] and not restored.get("unavailable")
    assert restored["counts"]["active"] == 2
    assert client.post(BASE + "/migration/preview").status_code == 409


@pytest.mark.parametrize("action", ["archived", "deleted", "retracted"])
def test_missing_library_cannot_resurrect_an_owner_removed_card(migrated, action, capsys):
    root, client, card = migrated
    with closing(HubStore(root)) as store:
        # Hold both MCP servers open. The CLI opens a fresh reader on each call.
        compact = mcp_server.build_mcp_server(store, profile="compact")
        lite = mcp_server.build_mcp_server(store, profile="lite")

        async def call(server, name, **args):
            try:
                return str(await server.call_tool(name, args))
            except ToolError as exc:
                return str(exc)

        def command(*args):
            capsys.readouterr()
            status = cli.main(["--data-dir", str(root), *args, "--json"])
            assert status in (0, 1, 2)
            output = capsys.readouterr()
            return output.out + output.err

        def check_readers(*, visible, offline=False):
            replies = {
                "compact recall": asyncio.run(call(compact, "recall_memory", query=QUERY)),
                "compact expand": asyncio.run(call(compact, "expand_evidence", id=card.id)),
                "lite recall": asyncio.run(call(lite, "recall", query=QUERY)),
                "lite expand": asyncio.run(call(lite, "expand", id=card.id)),
                "CLI recall": command("recall", QUERY),
                "CLI expand": command("expand", card.id),
            }
            assert [k for k, v in replies.items() if (RETIRED in v) != visible] == []
            for name, text in replies.items():
                if name.endswith("recall"):
                    assert (VISIBLE in text) != offline, name

        check_readers(visible=True)
        body = {"card_id_or_path": card.rel_path, "expected_sha256": card.sha256}
        if action == "deleted":
            result = client.request("DELETE", BASE + "/card", json=body)
        else:
            result = client.post(BASE + "/card/archive", json={**body, "status": action})
        assert result.status_code == 200 and result.json()["ok"]
        check_readers(visible=False)
        folder, offline = root / "memory", root / "offline"
        folder.rename(offline)
        check_readers(visible=False, offline=True)
        assert not folder.exists()
        offline.rename(folder)
        check_readers(visible=False)
