"""Synthetic chat histories can be queried on-device without widening an export."""

from __future__ import annotations

import json
from contextlib import closing

import pytest
from test_capture_audience import _cloud

from context_collectors.ai_chat.archive import parse_archive_data
from context_collectors.ai_chat.web_capture import WebObservation, save_turns, web_events
from context_hub.mobile_export import export_mobile_snapshot
from context_hub.models import Privacy, PrivacyRuleIn, now_ms
from context_hub.store import HubStore, HubStoreError

_X = "LocalSyntheticTerrarium"
_TEXT = _X + " remember the ferns"


def _batch(at, text=_TEXT):
    return web_events(WebObservation(
        provider="chatgpt", host="chatgpt.com", session="terrarium", observed_at=at, incomplete=False,
        turns=[dict(id="seed", index=0, text=text, role="user")],
    ))


def _archive(at, text=_TEXT):
    return parse_archive_data([{
        "conversation_id": "terrarium", "current_node": "seed",
        "mapping": {"seed": {"message": {
            "id": "seed", "author": {"role": "user"}, "create_time": at / 1000,
            "content": {"content_type": "text", "parts": [text]},
        }}},
    }]).events


@pytest.mark.parametrize("first", ["web", "archive"])
def test_local_agent_can_retrace_both_sources_without_cloud_or_mobile_access(tmp_path, first):
    at = now_ms() - 60_000
    web, archive = _batch(at), _archive(at)
    a, b = (web, archive) if first == "web" else (archive, web)
    with closing(HubStore(tmp_path / "hub")) as store:
        assert save_turns(store, a)["created"] == 1
        key = store.list_raw(agent=True)[0]["id"]
        save_turns(store, b)
        store.rebuild_from_l0()
        (record,) = store.list_raw(agent=True)
        assert record["id"] == key and record["privacy"]["device_bound"] is True
        local = store.get_context_pack(query="ferns", agent=True, max_tokens=2000)
        assert _X in str(local) and key in str(local)
        payload, err, _, _ = _cloud(store, "expand_evidence", id=key)
        assert err and _X not in str(payload)
        recall, err, _, _ = _cloud(store, query="ferns")
        assert not err and _X not in str(recall) and key not in str(recall)
        folder = tmp_path / "mobile"
        export_mobile_snapshot(store, folder)
        assert not any(_X.encode() in f.read_bytes() for f in folder.rglob("*") if f.is_file())
        store.delete_raw(key)
        store.rebuild_from_l0()
        for batch in (a, b):
            assert save_turns(store, batch).get("deleted_skipped") == 1
        assert not store.list_raw(agent=True)
        assert _X not in str(store.get_context_pack(query="ferns", agent=True, max_tokens=2000))


@pytest.mark.parametrize("locked", [False, True])
def test_reimport_cannot_upgrade_a_restricted_pre_ceiling_web_turn(tmp_path, locked):
    at = now_ms() - 60_000
    previous, = _batch(at, "old version")
    previous.privacy = Privacy(tier="local_only", locked=locked)
    previous.context.update(native_session_id="terrarium", session_id="web~chatgpt~terrarium")
    with closing(HubStore(tmp_path)) as store:
        old = store.ingest_event(previous)["event"]
        assert not old["privacy"].get("device_bound")
        for retry in (_batch(at + 1), _archive(at + 2), _batch(at + 3)):
            save_turns(store, retry)
            store.rebuild_from_l0()
            (only,) = store.list_raw(agent=False)
            assert only["id"] == old["id"] and only["privacy"]["tier"] == "local_only"
            assert not store.list_raw(agent=True)


@pytest.mark.parametrize("block", ["local_only_domains", "blocked_domains", "paused", "rule"])
def test_recheck_permissions_after_parsing(tmp_path, block):
    events = _batch(now_ms() - 60_000)
    with closing(HubStore(tmp_path)) as store:
        if block == "rule":
            store.upsert_privacy_rule(PrivacyRuleIn(
                scope="connector", match_value="chat-history/chatgpt", default_tier="local_only", priority=10,
            ))
            save_turns(store, events)
            assert store.list_raw(agent=False)[0]["privacy"]["tier"] == "local_only"
        else:
            if block == "paused":
                (tmp_path / "privacy_pause.json").write_text('{"paused":true}')
            else:
                (tmp_path / "browser_config.json").write_text(json.dumps({block: ["chatgpt.com"]}))
            with pytest.raises(HubStoreError):
                save_turns(store, events)
            assert not store.list_raw(agent=False)
        assert not store.list_raw(agent=True)
