"""Browser evidence projections in the permissioned stream and the local owner views."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_hub.browser_evidence import browser_evidence
from context_hub.models import PrivacyRuleIn, now_ms
from context_hub.store import HubStore

_URL = "https://docs.example.org/guide"


def _event(kind: str, seq: int, **context):
    suffix = {"page_read": "", "page_pin": "#pin-", "excerpt": "#ex-", "page_activity": "#act-"}[
        kind
    ]
    activity = kind == "page_activity"
    return {
        "source": "browser",
        "kind": kind,
        "actor": "self",
        "t_start": now_ms() - 10_000 + seq,
        "content": {
            "title": "" if activity else "Example",
            "url": _URL,
            "url_norm": _URL,
            "text": "" if activity else "Sample text",
        },
        "context": {
            "capture_method": "mv3",
            "profile_ref": "refexample",
            "tab_ref": "tabexample",
            "engine": "chromium",
            "visit_id": "trip",
            "page_ref": "guide",
            "capture_seq": seq,
            "duration_source": "foreground",
            "dwell_ms": 4200,
            "scroll_depth": 0.8,
            **context,
        },
        "provenance": {
            "connector": "browser-mv3",
            "locator": _URL,
            "source_id": "mv3:trip" + (suffix + str(seq) if suffix else ""),
        },
        "privacy": {"tier": "shareable"},
    }


def test_history_evidence_never_infers_body_or_interactions_from_length():
    visit = {
        "kind": "page_visit",
        "t_start": 42,
        "content": {"text": "example" * 5000},
        "provenance": {"connector": "read-for-agent/chrome"},
        "context": {
            "browser": "private-label",
            "profile": "private-label",
            "visit_count": 99,
            "dwell_ms": 123,
            "action": "submit",
            "content_source": "dom",
        },
    }
    info = browser_evidence(visit)
    assert info["capture_method"] == "history" and info["content_source"] == "unknown"
    assert info["action"] == "none" and info["foreground_ms"] is None and info["visit_ref"] is None
    assert "private-label" not in json.dumps(info)
    visit["context"].update(
        profile_ref="profile",
        visit_id=1,
        page_ref="page",
        duration_source="visit_duration",
        content_source="public_refetch",
        content_observed_at_ms=65000,
        truncated=True,
        synced_visit=True,
    )
    info = browser_evidence(visit)
    assert info["history_duration_ms"] == 123 and info["synced_visit"]
    assert info["content_source"] == "public_refetch" and info["content_observed_at_ms"] == 65000
    assert info["truncated"] and info["foreground_ms"] is None
    visit["context"]["visits"] = [
        {"visit_id": 1, "t_start": 42, "dwell_ms": 23},
        {"visit_id": 2, "t_start": 52, "dwell_ms": 100},
    ]
    group = browser_evidence(visit)
    assert group["visit_ref"] is None and len(group["visits"]) == 2
    assert group["visits"][0]["visit_ref"] == info["visit_ref"] != group["visits"][1]["visit_ref"]


def test_owner_views_share_evidence_and_agent_excludes_private_activities(tmp_path: Path):
    store = HubStore(tmp_path)
    store.upsert_privacy_rule(
        PrivacyRuleIn(
            scope="source",
            match_value="browser",
            default_tier="shareable",
            priority=1,
        )
    )
    page = _event("page_read", 1, content_source="dom", scrollable=True, truncated=False)
    clip = _event("excerpt", 2, capture_trigger="implicit_copy", action_source="trusted_event")
    pin = _event("page_pin", 3, content_source="metadata", action_source="extension_command")
    click = _event("page_activity", 4, action="link_click", action_source="trusted_event")
    assert store.ingest_batch([page, clip, pin, click])["created"] == 4
    rows = {item["kind"]: item for item in store.list_raw(agent=True)}
    assert set(rows) == {"page_read", "excerpt", "page_pin"}
    info = {key: browser_evidence(row) for key, row in rows.items()}
    assert info["page_read"]["scroll_depth"] == 0.8 and info["page_read"]["foreground_ms"] == 4200
    assert info["excerpt"]["action"] == "copy_event" and info["excerpt"]["scroll_depth"] is None
    assert info["page_pin"]["action"] == "pin" and info["page_pin"]["content_source"] == "metadata"
    assert len({item["visit_ref"] for item in info.values()}) == 1
    assert "refexample" not in json.dumps(info) and "tabexample" not in json.dumps(info)
    client = TestClient(create_workbench_app(tmp_path))
    for endpoint in ("/api/channels/source/browser/events", "/api/channels/browser/recent"):
        response = client.get(endpoint)
        assert response.status_code == 200
        items = {item["kind"]: item["browser_evidence"] for item in response.json()["items"]}
        assert items["page_activity"]["action"] == "link_click"
        assert items["page_activity"]["visit_ref"] == info["page_read"]["visit_ref"]
        assert items["page_read"] == info["page_read"]
    row = rows["page_read"]
    store.update_raw_privacy(row["id"], "local_only")
    assert row["id"] not in {item["id"] for item in store.list_raw(agent=True)}


def test_route_visit_and_profile_are_independent():
    event = _event("page_read", 1, content_source="dom")
    first = browser_evidence(event)
    event["context"].update(visit_id="other")
    again = browser_evidence(event)
    assert first["page_ref"] == again["page_ref"] and first["visit_ref"] != again["visit_ref"]
    event["context"].update(profile_ref="elsewhere")
    assert browser_evidence(event)["page_ref"] != first["page_ref"]
    event["context"].update(profile_ref="refexample", page_ref="another", visit_id="trip")
    assert browser_evidence(event)["visit_ref"] != first["visit_ref"]


def test_deliberate_page_signals_keep_evidence_after_later_activity(tmp_path):
    from contextlib import closing

    with closing(HubStore(tmp_path)) as store, TestClient(create_workbench_app(tmp_path)) as client:
        page = _event("page_read", 1, content_source="dom")
        pin = _event("page_pin", 2, content_source="metadata", action_source="extension_command")
        pin["content"]["text"] = ""
        clip = _event("excerpt", 3, capture_trigger="active_selection", action_source="extension_command")
        activity = _event("page_activity", 4, action="scroll", action_source="viewport")
        store.ingest_batch([page, pin, clip, activity])
        ids = {row["kind"]: row["id"] for row in store.list_raw(agent=False)}
        path = "/api/channels/browser/objects"
        item, = client.get(path, params={"domain": "docs.example.org", "action": "pin"}).json()["items"]
        assert client.get(path, params={"domain": "docs.example.org.", "action": "pin"}).json()["items"] == [item]
        assert item["last_action"]["action"] == "scroll"
        assert set(item["evidence_ids"]) == set(ids.values())
        assert item["relationship"]["pinned"]["evidence_id"] == ids["page_pin"]
        assert item["relationship"]["clipped"]["evidence_id"] == ids["excerpt"]
        detail = client.get(path + "/" + item["id"]).json()
        assert {r["kind"] for r in detail["history"] if r["evidence"] == "extension_command"} == {
            "page_pin", "excerpt",
        }
        store.delete_raw(ids["page_pin"])
        assert not client.get(path, params={"action": "pin"}).json()["items"]
        remaining, = client.get(path).json()["items"]
        assert ids["page_pin"] not in remaining["evidence_ids"]
        assert remaining["relationship"]["pinned"]["value"] is None
        assert remaining["relationship"]["clipped"]["value"] is True


def test_placeholder_reads_never_extend_a_later_article_or_outlive_it(tmp_path):
    from contextlib import closing

    with closing(HubStore(tmp_path)) as store, TestClient(create_workbench_app(tmp_path)) as client:
        for seq, (title, dwell) in enumerate([("Loading", 14000), ("Guide", 2000), ("Redirecting", 5000)], 1):
            event = _event("page_read", seq, content_source="dom", visit_id=f"v{seq}", dwell_ms=dwell)
            event["provenance"]["source_id"] = f"mv3:v{seq}"
            event["content"].update(title=title, text="Article text" if seq == 2 else title)
            store.ingest_event(event)
        path = "/api/channels/browser/objects"
        item, = client.get(path).json()["items"]
        assert item["attention"]["foreground_ms"] == 2000 and item["attention"]["visits"] == 1
        store.delete_raw(item["content_evidence_id"])
        assert client.get(path + "/" + item["id"]).status_code == 404
        assert len(store.list_raw(agent=False)) == 2
