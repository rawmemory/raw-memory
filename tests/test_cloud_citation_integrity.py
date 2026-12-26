"""Generated citation handles must survive the cloud text filter, which stays active for content."""
from __future__ import annotations

from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from context_hub import context_brief, context_stream, remote_mcp
from context_hub.context_changes import digest
from context_hub.models import now_ms
from context_hub.privacy import redact_sensitive_text
from context_hub.store import HubStore

# A synthetic version string that contains a run matching the phone redactor.
VERSION = digest("fixture", 218)


def _meeting(hub, key, when, *, tier="shareable", title=None):
    # Existing remote grants cover portable history only. Fresh calendar rows stay device-bound.
    hub.ingest_event({
        "id": key, "source": "calendar.local", "kind": "calendar_event", "actor": "self",
        "project": "paper", "privacy": {"tier": tier}, "t_start": when, "t_end": when + 1800000,
        "content": {"title": title or ("Review " + VERSION), "text": "Note " + VERSION},
        "context": {"state": "confirmed"}, "valid_until": when + 3600000,
        "provenance": {"connector": "fixture", "source_id": key},
    }, write_l0=False)


@pytest.fixture
def client(tmp_path):
    with closing(HubStore(tmp_path)) as hub:
        server = remote_mcp.create_remote_mcp_app(
            tmp_path, public_base_url_getter=lambda: "https://sample.example.test",
        )
        key, _ = remote_mcp.RemoteMCPGrantStore(tmp_path).create_static_grant(
            label="Sample", client_preset="custom", scopes=["memories:read"],
        )
        with TestClient(server) as transport:
            def call(name, **params):
                response = transport.post("/mcp", headers={"Authorization": "Bearer " + key}, json={
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": params},
                })
                assert response.status_code == 200
                return response.json()["result"]
            yield hub, call


def test_remote_generated_version_roundtrips_but_the_same_bytes_in_content_are_redacted(client, monkeypatch):
    hub, call = client
    start = now_ms() + 60000
    original = context_stream.event_stamp

    def sample(row):
        if row["id"] == "ev_public" and row["title"].startswith("Review"):
            return VERSION
        return original(row)

    monkeypatch.setattr(context_stream, "event_stamp", sample)
    monkeypatch.setattr(context_brief, "event_stamp", sample)
    _meeting(hub, "ev_public", start)
    _meeting(hub, "ev_private", start, tier="local_only")
    _meeting(hub, "ev_masked", start, tier="redacted")
    clean, tags = redact_sensitive_text(VERSION)
    assert tags == ["cn_mobile"] and clean != VERSION
    response = call("recall_memory", scope="brief")
    item, = response["structuredContent"]["items"]
    assert item["id"] == "ev_public" and item["stamp"] == VERSION
    assert VERSION not in response["content"][0]["text"] and clean in item["title"]
    pin = {"id": item["id"], "stamp": item["stamp"]}
    page = call("expand_evidence", **pin)["structuredContent"]
    assert page["stamp"] == VERSION and page["text"] == "Note " + clean
    _meeting(hub, "ev_public", start, title="Updated")
    assert call("expand_evidence", **pin)["isError"]
    hub.update_raw_privacy("ev_public", "local_only")
    assert not call("recall_memory", scope="brief")["structuredContent"]["items"]


def test_opaque_overlap_uses_the_same_public_reference_as_its_visible_target(client, monkeypatch):
    hub, call = client
    start = now_ms() + 60000
    original = context_stream.event_ref
    monkeypatch.setattr(context_stream, "event_ref", lambda key: VERSION if key == "event:second" else original(key))
    _meeting(hub, "ev_first", start)
    _meeting(hub, "event:second", start + 1000)
    rows = call("recall_memory", scope="brief")["structuredContent"]["items"]
    assert rows[1]["id"] == "opaque." + VERSION
    assert rows[0]["overlaps"] == [rows[1]["id"]]
    assert rows[1]["overlaps"] == [rows[0]["id"]]
    hub.update_raw_privacy("event:second", "local_only")
    only, = call("recall_memory", scope="brief")["structuredContent"]["items"]
    assert "overlaps" not in only


def test_generic_cloud_data_has_no_new_exemption_for_user_supplied_stamp_or_lists():
    raw = {"stamp": VERSION, "overlaps": [VERSION], "nested": {"stamp": VERSION}}
    expected = redact_sensitive_text(VERSION)[0]
    assert remote_mcp._sanitize_cloud_value(raw) == {
        "stamp": expected, "overlaps": [expected], "nested": {"stamp": expected},
    }


def test_cloud_projection_never_preserves_unverified_aliases_or_nested_values():
    from context_hub.store import HubStoreError

    original = {
        "id": "ev_demo", "stamp": VERSION, "source": "calendar.local", "until": "2026-01-01T10:00+00:00",
        "title": VERSION, "nested": {"stamp": VERSION}, "overlaps": ["ev_removed", "ev_missing"],
    }
    removed = {**original, "id": "ev_removed", "privacy": {"tier": "local_only"}}
    result = remote_mcp._cloud_brief({"items": [original, removed]})
    row, = result["items"]
    assert row["stamp"] == VERSION and VERSION not in row["title"]
    assert VERSION not in row["nested"]["stamp"] and "overlaps" not in row
    assert original["overlaps"] == ["ev_removed", "ev_missing"]
    for invalid in (None, 1, "", "bad", VERSION + "0"):
        with pytest.raises(HubStoreError):
            remote_mcp._cloud_citation({**original, "stamp": invalid})
    for key in ("session_ref", "actor_ref", "workspace_ref", "ref"):
        valid = remote_mcp._cloud_citation({**original, key: VERSION})
        assert valid[key] == VERSION
        invalid = remote_mcp._cloud_citation({**original, key: "text " + VERSION})
        assert VERSION not in invalid[key]
