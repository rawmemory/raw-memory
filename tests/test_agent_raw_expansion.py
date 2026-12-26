"""Direct IDs are references, not permanent grants to the original text."""

import asyncio
import json
from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from mcp.server.fastmcp.exceptions import ToolError

from context_hub import cli, context_stream, mcp_server, store
from context_hub.api import create_app
from context_hub.blob_store import INLINE_BODY_LIMIT
from context_hub.context_stream import RawContext
from context_hub.models import now_ms
from context_hub.remote_mcp import _execute_cloud_tool
from context_hub.store import HubStore, HubStoreError


@pytest.fixture(params=[False, True], ids=["sqlite", "markdown"])
def hub(tmp_path, request):
    with closing(HubStore(tmp_path, initialize_memory=request.param)) as hub:
        assert hub.markdown_authority is request.param
        yield hub


def _put(hub, label, *, voice=None, bound=False, offset=0, **fields):
    event = {
        "id": f"ev_{label}",
        "source": "voice" if voice else "notes.manual",
        "kind": "transcript_segment" if voice else "note",
        "actor": "unknown" if voice else "owner",
        "t_start": now_ms() - 60_000 + offset,
        "episode_id": "ep_synthetic",
        "provenance": {"connector": "test", "source_id": label},
        "privacy": {"tier": "shareable", "device_bound": bound},
        "context": (
            {"capture_mode": voice, "duration_seconds": 30, "speech_ratio": 0.7} if voice else {}
        ),
        "content": {"title": "Fixture", "text": f"OriginalPoppy{label} is the meeting proposal."},
        **fields,
    }
    return hub.ingest_event(event, sync_md=False)["event"]["id"]


def _remote(hub, raw_id, **options):
    return _execute_cloud_tool(
        hub.data_dir,
        {"scopes": ["memories:read"]},
        "expand_evidence",
        {"id": raw_id, **options},
    )


def _blocked(hub, raw_id, **options):
    result, error, status, count = _remote(hub, raw_id, **options)
    assert error and status in {"not_found", "blocked_privacy"} and count == 0
    assert "OriginalPoppy" not in str(result)


@pytest.mark.parametrize("case", ["expired", "unreviewed"])
def test_raw_body_page_and_singleton_window_enforce_current_visibility(hub, case, capsys):
    options = {"valid_until": now_ms() - 1} if case == "expired" else {"voice": "always_on"}
    raw_id = _put(hub, case, **options)
    for read in (
        lambda agent: hub.get_raw(raw_id, agent=agent),
        lambda agent: hub.get_raw_content(raw_id, agent=agent, offset=2, limit=20),
        lambda agent: hub.get_evidence_context_window(raw_id, before=0, after=0, agent=agent),
        lambda agent: hub.expand(raw_id, agent=agent, level="raw", offset=2),
    ):
        assert "iginalPoppy" in str(read(False))
        with pytest.raises(HubStoreError) as error:
            read(True)
        assert error.value.status == 404

    args = ["--data-dir", str(hub.data_dir), "expand", raw_id, "--json"]
    assert cli.main(args) == 1
    output = capsys.readouterr()
    assert json.loads(output.out)["error"] == "not_found"
    assert "OriginalPoppy" not in output.out + output.err
    server = mcp_server.build_mcp_server(hub, profile="compact")
    with pytest.raises(ToolError, match="not found"):
        asyncio.run(server.call_tool("expand_evidence", {"id": raw_id}))
    # Even an exact version match cannot grant access to the underlying event.
    with hub.read_snapshot() as conn:
        row = conn.execute("SELECT * FROM raw_events WHERE id=?", (raw_id,)).fetchone()
        stamp = context_stream.event_stamp(row)
    with pytest.raises(ToolError, match="unavailable"):
        asyncio.run(server.call_tool("expand_evidence", {"id": raw_id, "stamp": stamp}))
    _blocked(hub, raw_id, stamp=stamp)
    _blocked(hub, raw_id, kind="raw", context_before=0, context_after=0)
    _blocked(hub, raw_id)


def test_next_page_cannot_read_blob_after_expiry(hub, monkeypatch):
    deadline = now_ms() + 60_000
    body = "sample " * (INLINE_BODY_LIMIT // 7 + 1) + "OriginalPoppyTail"
    key = _put(hub, "paged", valid_until=deadline, content={"text": body})
    page = hub.get_raw_content(key, agent=True, limit=INLINE_BODY_LIMIT)
    assert page["storage"] == "blob" and page["has_more"]
    offset = page["next_offset"]
    monkeypatch.setattr(store, "now_ms", lambda: deadline)
    assert "OriginalPoppyTail" in hub.get_raw_content(key, offset=offset)["text"]
    with pytest.raises(HubStoreError):
        hub.get_raw_content(key, agent=True, offset=offset)
    _blocked(hub, key, offset=offset, context_before=0, context_after=0)


@pytest.mark.parametrize("change", ["expiry", "withdraw", "delete"])
def test_neither_old_stamp_nor_unpinned_id_can_bypass_withdrawal(hub, monkeypatch, change):
    expires = now_ms() + 60_000
    raw_id = _put(hub, "limited", valid_until=expires)
    stamp = RawContext(hub).expand(raw_id)["stamp"]
    for options in ({}, {"stamp": stamp}):
        result, error, status, count = _remote(hub, raw_id, **options)
        assert not error and status == "ok" and count == 1
        assert "OriginalPoppylimited" in str(result)
    if change == "expiry":
        monkeypatch.setattr(store, "now_ms", lambda: expires)
        monkeypatch.setattr(context_stream, "now_ms", lambda: expires)
    elif change == "withdraw":
        hub.update_raw_privacy(raw_id, "local_only")
    else:
        hub.delete_raw(raw_id)
    with pytest.raises(HubStoreError):
        RawContext(hub).expand(raw_id, stamp=stamp)
    with pytest.raises(HubStoreError):
        mcp_server.execute_expand(hub, item_id=raw_id)
    _blocked(hub, raw_id, stamp=stamp)
    _blocked(hub, raw_id, kind="raw")
    _blocked(hub, raw_id)


def test_neighbours_follow_same_rules_as_anchor_and_device_scope(hub):
    expired = _put(hub, "expired", valid_until=now_ms() - 1)
    bound = _put(hub, "bound", bound=True, offset=1000)
    anchor = _put(hub, "anchor", offset=2000)
    unverified = _put(hub, "unverified", voice="always_on", offset=3000)
    live = _put(hub, "live", offset=4000)

    def turns(window):
        return [turn["raw_id"] for turn in window["turns"]]

    options = {"before": 3, "after": 3}
    assert turns(hub.get_evidence_context_window(anchor, agent=False, **options)) == [
        expired,
        bound,
        anchor,
        unverified,
        live,
    ]
    assert turns(hub.get_evidence_context_window(anchor, agent=True, **options)) == [
        bound,
        anchor,
        live,
    ]
    assert hub.get_raw(bound, agent=True)["id"] == bound
    _blocked(hub, bound)
    _blocked(hub, bound, stamp=RawContext(hub).expand(bound)["stamp"])
    result, error, status, count = _remote(hub, anchor, context_before=3, context_after=3)
    assert not error and status == "ok" and count == 1
    assert turns(result["exchange_window"]) == [anchor, live]
    for label in ("expired", "unverified", "bound"):
        assert "OriginalPoppy" + label not in str(result)


@pytest.mark.parametrize("kind", ["raw", "memory"])
def test_remote_discards_partial_result_on_withdrawal_during_window(hub, monkeypatch, kind):
    raw_id = _put(hub, "race")
    item_id = raw_id
    if kind == "memory":
        item_id = hub.save_manual_memory(
            {
                "title": "Approved plan",
                "body": "OriginalPoppyrace is the meeting proposal.",
                "kind": "workflow",
                "evidence_ids": [raw_id],
            },
            sync_md=False,
        )["id"]
        allowed, error, _, _ = _remote(hub, item_id)
        assert not error and "OriginalPoppyrace" in str(allowed)
    original = HubStore.get_evidence_context_window

    def withdraw_then_read(self, anchor, **kwargs):
        hub.update_raw_privacy(anchor, "local_only")
        return original(self, anchor, **kwargs)

    monkeypatch.setattr(HubStore, "get_evidence_context_window", withdraw_then_read)
    _blocked(hub, item_id)
    assert hub.get_raw(raw_id)["privacy"]["tier"] == "local_only"


def test_agent_http_event_list_search_and_direct_reads_are_consistent(hub):
    expired = _put(hub, "expired", valid_until=now_ms() - 1)
    unverified = _put(hub, "unverified", voice="always_on")
    live = _put(hub, "live", voice="manual")
    app = create_app(hub.data_dir)
    headers = {"Authorization": "Bearer " + app.state.agent_token}
    with TestClient(app) as client:
        for raw_id in (expired, unverified):
            for suffix in ("", "/content?offset=2"):
                url = f"/api/v2/events/{raw_id}{suffix}"
                assert "iginalPoppy" in client.get(url).text
                refused = client.get(url, headers=headers)
                assert refused.status_code == 404 and "iginalPoppy" not in refused.text
        for params in ({}, {"q": "proposal"}, {"episode_id": "ep_synthetic"}):
            url = "/api/v2/events"
            owner = client.get(url, params=params).json()["items"]
            assert {item["id"] for item in owner} == {live, expired, unverified}
            agent = client.get(url, params=params, headers=headers).json()["items"]
            assert [item["id"] for item in agent] == [live]
