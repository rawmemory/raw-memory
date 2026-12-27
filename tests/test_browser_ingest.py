"""Synthetic extension deliveries via both local HTTP services and the Hub store."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_hub.api import create_app
from context_hub.models import PrivacyRuleIn, now_ms
from context_hub.store import HubStore, HubStoreError

_ORIGIN = {"Origin": "chrome-extension://" + "a" * 32}
_URL = "https://docs.example.test/page?part=3"
_BATCH = "/api/v2/events/batch"


def _capture(visit: str = "one", seq: int = 1, *, kind: str = "page_read") -> dict[str, Any]:
    suffix = {"page_read": "", "page_pin": f"#pin-{seq}", "excerpt": f"#ex-{seq}",
              "page_activity": f"#act-{seq}"}[kind]
    active = kind == "page_activity"
    ctx = {
        "capture_method": "mv3", "engine": "chromium", "visit_id": visit,
        "page_ref": "route1", "capture_seq": seq, "dwell_ms": 100, "scroll_depth": 0.1,
    }
    if suffix:
        ctx.update(parent_source_id=f"mv3:{visit}")
    if active:
        ctx.update(action="link_click", action_source="trusted_event")
    return {
        "source": "browser", "kind": kind, "t_start": now_ms() - 10_000, "actor": "self",
        "content": {"title": "" if active else "Fixture", "text": "" if active else "Sample article",
                    "url": _URL, "url_norm": _URL},
        "context": ctx, "privacy": {"tier": "shareable"},
        "provenance": {"connector": "browser-mv3", "source_id": f"mv3:{visit}{suffix}", "locator": _URL},
    }


def test_activity_device_grant_retains_exclusions_and_masks_query(tmp_path):
    from context_hub.delivery import external_delivery

    store = HubStore(tmp_path)
    capture = _capture(kind="page_activity")
    capture["privacy"].update(device_bound=True, locked=True)
    store.ingest_event(capture)
    [item] = store.list_raw(agent=True)
    assert "part=3" not in json.dumps(item)
    assert item["privacy"]["device_bound"] is True
    with external_delivery():
        assert not store.list_raw(agent=True)
    store.upsert_privacy_rule(PrivacyRuleIn(
        scope="source", match_value="browser", default_tier="local_only", priority=1,
    ))
    next_item = _capture("another", kind="page_activity")
    next_item["privacy"] = capture["privacy"]
    stored = store.ingest_event(next_item)["event"]
    assert stored["privacy"]["tier"] == "local_only"


def _make_shareable(store: HubStore) -> None:
    store.upsert_privacy_rule(PrivacyRuleIn(
        scope="source", match_value="browser", default_tier="shareable", priority=1,
    ))


@pytest.mark.parametrize("factory", [create_app, create_workbench_app])
def test_batch_browser_boundary_and_policy(tmp_path: Path, factory: Any) -> None:
    store = HubStore(tmp_path)
    _make_shareable(store)
    client = TestClient(factory(tmp_path), headers=_ORIGIN)
    cfg = tmp_path / "browser_config.json"
    event = _capture()
    for patch in ({"source": "clipboard"}, {"id": "forged"}, {"kind": "task_receipt"},
                  {"episode_id": "forged"}, {"provenance": {"connector": "history", "source_id": "a"}}):
        response = client.post(_BATCH, json={"events": [event, {**event, **patch}]})
        assert response.status_code == 403
    for data in ("{", '{"blocked_domains":"example.test"}', '{"sync_bookmarks":"no"}',
                 '{"min_dwell_ms":null}', '{"local_only_domains":[""]}', '{"blocked_domains":["bad/path"]}'):
        cfg.write_text(data)
        assert client.post(_BATCH, json={"events": [event]}).status_code == 503
    assert list(tmp_path.glob("browser_config.json.corrupt-*"))
    for rule in ("EXAMPLE.TEST.", "*.example.test", "www.docs.example.test", "example.test:8443"):
        cfg.write_text(json.dumps({"blocked_domains": [rule]}))
        assert client.post(_BATCH, json={"events": [event]}).status_code == 403
    cfg.write_text(json.dumps({"blocked_domains": ["archive.example.test"]}))
    alternate = {**event, "context": {**event["context"], "markdown_source_url": "https://archive.example.test/doc.md"}}
    assert client.post(_BATCH, json={"events": [alternate]}).status_code == 403
    assert list(store.raw_log.iter_events()) == []

    cfg.write_text(json.dumps({"local_only_domains": ["example.test"]}))
    assert client.post(_BATCH, json={"events": [event]}).status_code == 403
    assert list(store.raw_log.iter_events()) == []
    assert not store.list_raw(agent=False)
    assert not store.list_raw(agent=True)
    assert client.post("/api/v2/events/revoke", json={
        "source": "clipboard", "connector": "other", "source_id": "a",
    }).status_code == 403


def test_single_ingest_enforces_same_boundary_and_preserves_owner_access(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path))
    event = _capture()
    (tmp_path / "browser_config.json").write_text('{"blocked_domains":["example.test"]}')
    assert client.post("/api/v2/events", headers=_ORIGIN, json=event).status_code == 403
    other = {**event, "source": "clipboard", "kind": "copy", "context": {},
             "provenance": {"connector": "clipboard", "source_id": "c"}}
    assert client.post("/api/v2/events", headers=_ORIGIN, json=other).status_code == 403
    assert client.post("/api/v2/events", json=other).status_code == 201


def test_page_snapshot_retry_order_identity_and_l0_rebuild(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "original")
    first = _capture()
    raw_id = store.ingest_event(first)["event"]["id"]
    later = {**first, "context": {**first["context"], "capture_seq": 3, "dwell_ms": 7000,
                                  "content_source": "dom", "truncated": True}}
    updated = store.ingest_event(later)
    assert updated["status"] == "updated" and updated["event"]["id"] == raw_id
    assert store.ingest_event(later)["status"] == "existing"
    stale = {**first, "content": {**first["content"], "text": "outdated text"}}
    assert store.ingest_event(stale)["status"] == "existing"
    current = store.get_raw(raw_id)
    assert current["context"]["dwell_ms"] == 7000 and current["body_text"] == "Sample article"
    assert current["revision"] == 2
    assert len(list(store.raw_log.iter_events())) == 2
    for illegal in ({"visit_id": "other"}, {"page_ref": "other"}, {"capture_seq": False},
                    {"capture_seq": -1}, {"capture_seq": 1.2}, {"scroll_depth": 4}):
        with pytest.raises(HubStoreError):
            store.ingest_event({**later, "context": {**later["context"], **illegal}})
    new_page = {**later, "content": {**later["content"], "url": _URL + "0", "url_norm": _URL + "0"},
                "provenance": {**later["provenance"], "locator": _URL + "0"}}
    with pytest.raises(HubStoreError, match="identity conflict"):
        store.ingest_event(new_page)
    for kind in ("page_pin", "excerpt", "page_activity"):
        assert store.ingest_event(_capture(seq=5, kind=kind))["status"] == "created"
    rebuilt = HubStore(tmp_path / "rebuilt")
    shutil.copytree(store.raw_log.root, rebuilt.raw_log.root, dirs_exist_ok=True)
    rebuilt.rebuild_from_l0()
    assert len(rebuilt.list_raw(agent=False)) == 4
    assert rebuilt.get_raw(raw_id)["context"]["capture_seq"] == 3
    # A stale delivery can still tighten privacy without rolling back content.
    store.ingest_event({**stale, "privacy": {"tier": "local_only", "locked": True}})
    assert store.get_raw(raw_id)["privacy"]["tier"] == "local_only"
    assert store.get_raw(raw_id)["body_text"] == "Sample article"


@pytest.mark.parametrize("factory", [create_app, create_workbench_app])
def test_actions_confined_to_owner_no_fields_or_query_and_no_cross_page_join(tmp_path: Path, factory: Any) -> None:
    store = HubStore(tmp_path)
    _make_shareable(store)
    client = TestClient(factory(tmp_path), headers=_ORIGIN)
    event = _capture(kind="page_activity")
    for invalid in ({"action": "value"}, {"action_source": "viewport"},
                    {"field_value": "refuse"}, {"parent_source_id": "mv3:other"}):
        bad = {**event, "context": {**event["context"], **invalid}}
        assert client.post(_BATCH, json={"events": [bad]}).status_code == 400
    bad = {**event, "content": {**event["content"], "text": "must not be retained"}}
    assert client.post(_BATCH, json={"events": [bad]}).status_code == 400
    assert client.post(_BATCH, json={"events": [event]}).json()["created"] == 1
    [stored] = store.list_raw(agent=False)
    assert stored["privacy"]["tier"] == "local_only" and stored["privacy"]["locked"]
    assert "part=3" not in json.dumps(list(store.raw_log.iter_events()))
    assert not store.list_raw(agent=True)
    assert stored["id"] not in json.dumps(store.list_raw(agent=True))
    with pytest.raises(HubStoreError):
        store.get_raw(stored["id"], agent=True)
    for tier in ("redacted", "shareable"):
        with pytest.raises(HubStoreError, match="must remain local"):
            store.update_raw_privacy(stored["id"], tier)
    page = _capture(seq=2)
    conflict = {**page, "context": {**page["context"], "page_ref": "other"}}
    assert client.post(_BATCH, json={"events": [conflict]}).status_code == 409
    assert client.post(_BATCH, json={"events": [page]}).json()["created"] == 1
    assert len(store.list_raw(agent=True)) == 1


def test_legacy_clip_url_cleanup_and_revoke(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path), headers={**_ORIGIN, "X-RawMemory-Revoke-Token": "53" * 32})
    store = HubStore(tmp_path)
    dirty_url = _URL + "&token=remove_this"
    parent = dirty_url + "#session"
    sid = parent + "#clip-fixture"
    legacy = _capture(kind="excerpt")
    legacy["context"] = {"markdown_source_url": dirty_url, "parent_source_id": parent}
    legacy["provenance"].update(source_id=sid, locator=dirty_url)
    response = client.post(_BATCH, json={"events": [legacy]})
    assert response.json()["created"] == 1
    [stored] = list(store.raw_log.iter_events())
    assert "remove_this" not in json.dumps(stored)
    assert stored["provenance"]["source_id"] == _URL + "#session#clip-fixture"
    response = client.post("/api/v2/events/revoke", json={
        "source": "browser", "connector": "browser-mv3", "source_id": sid,
    })
    assert response.json()["deleted"]
    assert client.post(_BATCH, json={"events": [legacy]}).json()["deleted_skipped"] == 1


@pytest.mark.parametrize("factory", [create_app, create_workbench_app])
def test_late_browser_identity_conflict_stops_batch_before_first_chunk(tmp_path: Path, factory: Any) -> None:
    store = HubStore(tmp_path)
    client = TestClient(factory(tmp_path), headers=_ORIGIN)
    first = _capture()
    assert client.post(_BATCH, json={"events": [first]}).json()["created"] == 1
    stale = _capture(seq=2)
    stale["context"]["page_ref"] = "route2"
    batch = [_capture(f"fresh{i}") for i in range(26)]
    for bad in ([*batch, stale], [*batch, first, stale]):
        assert client.post(_BATCH, json={"events": bad}).status_code == 409
        assert len(list(store.raw_log.iter_events())) == 1
        assert len(store.list_raw(agent=False)) == 1
    assert client.post(_BATCH, json={"events": batch}).json()["created"] == len(batch)


def test_history_user_domain_restriction_survives_generic_browser_rule(tmp_path: Path) -> None:
    store = HubStore(tmp_path)
    _make_shareable(store)
    history = _capture()
    history.update(
        kind="page_visit",
        provenance={"connector": "history", "source_id": "history-1"},
        context={"capture_method": "history", "visit_id": 1},
        privacy={"tier": "local_only", "pii_tags": ["user_local_only_domain"]},
    )
    event = store.ingest_event(history)["event"]
    assert event["privacy"]["tier"] == "local_only" and event["privacy"]["locked"]
    assert not store.list_raw(agent=True)


def test_old_browser_archive_is_unchanged_by_append_and_rebuild(tmp_path: Path) -> None:
    store = HubStore(tmp_path)
    legacy = _capture()
    sid = "https://docs.example.test/page?utm_source=fixture#legacy"
    legacy.update(id="old-event", context={"capture_method": "mv3", "dwell_ms": 900})
    legacy["provenance"]["source_id"] = sid
    bucket = store.raw_log.append(legacy)
    original = bucket.read_bytes()
    store.rebuild_from_l0()
    assert bucket.read_bytes() == original
    assert store.get_raw("old-event")["provenance"]["source_id"] == sid
    fresh = _capture()
    fresh["t_start"] = legacy["t_start"]
    store.ingest_event(fresh)
    assert bucket.read_bytes().startswith(original)
    assert len(bucket.read_bytes().splitlines()) == 2
    latest = {**fresh, "context": {**fresh["context"], "capture_seq": 2, "dwell_ms": 550}}
    store.ingest_event(latest)
    archived = bucket.read_bytes()
    assert archived.startswith(original) and len(archived.splitlines()) == 3
    store.ingest_event(fresh)
    store.rebuild_from_l0()
    assert bucket.read_bytes() == archived
