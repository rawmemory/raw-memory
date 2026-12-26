"""Right-click Notes are private, explicit events distinct from a site's controls."""

from __future__ import annotations

import json
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_hub.api import create_app
from context_hub.browser_evidence import browser_evidence, display_dwell, owner_browser_target
from context_hub.browser_ingest import validate_capture
from context_hub.models import PrivacyRuleIn, RawEventIn, now_ms
from context_hub.store import HubStore, HubStoreError

_PAGE = "https://stream.example.test/home"
_POST = "https://stream.example.test/posts/31"
_ITEM = "ab" * 8
_AT = now_ms() - 30_000
_ORIGIN = {"Origin": "chrome-extension://" + "c" * 32}


def _note(target="page", n=1, *, in_post=False):
    ctx = {
        "capture_method": "mv3", "engine": "chromium", "duration_source": "foreground",
        "profile_ref": "profile", "visit_id": "visit", "page_ref": "page", "capture_seq": n,
        "parent_source_id": "mv3:visit", "curation_tier": "raw", "scroll_depth": 0, "dwell_ms": 500,
        "word_count": 2, "content_observed_at_ms": _AT, "truncated": False, "note_target": target,
        "content_source": "selection" if target == "selection" else "dom",
        "action": "note", "action_source": "extension_command",
    }
    if in_post or target == "post":
        ctx.update(item_url=_POST, item_ref=_ITEM)
    return {
        "source": "browser", "kind": "content_note", "actor": "self",
        "t_start": _AT + n, "t_end": _AT + n, "context": ctx,
        "content": {"title": "Example", "text": "Interesting detail", "url": _PAGE, "url_norm": _PAGE},
        "provenance": {"connector": "browser-mv3", "source_id": f"mv3:visit#note-{n}", "locator": _PAGE},
        "privacy": {"tier": "shareable", "locked": False},
    }


@pytest.mark.parametrize("app", [create_app, create_workbench_app])
def test_notes_stay_locked_and_bind_to_their_own_snapshot(tmp_path, app):
    events = [_note(), _note("selection", 2), _note("post", 3), _note("selection", 4, in_post=True)]
    events[0]["context"].update(content_source="metadata", word_count=0)
    events[0]["content"]["text"] = ""
    events[2]["content"].update(author="Fixture", text="x" * 4096)
    with closing(HubStore(tmp_path)) as store, TestClient(app(tmp_path)) as client:
        store.upsert_privacy_rule(PrivacyRuleIn(scope="source", match_value="browser", default_tier="shareable", priority=1))
        for count in ("created", "existing"):
            res = client.post("/api/v2/events/batch", json={"events": events}, headers=_ORIGIN)
            assert res.status_code == 201, res.text
            assert res.json()[count] == 4
        assert not store.list_raw(agent=True)
        notes = sorted(store.list_raw(agent=False), key=lambda r: r["t_start"])
        assert len(notes) == 4
        for ev, original in zip(notes, events, strict=True):
            assert ev["kind"] == "content_note"
            assert ev["privacy"]["locked"] and ev["privacy"]["tier"] == "local_only"
            assert not ev["project"] and not ev["episode_id"]
            evd = browser_evidence(ev)
            assert evd["action"] == "note" and evd["action_source"] == "extension_command"
            assert evd["note_target"] == original["context"]["note_target"]
            assert evd["content_source"] == original["context"]["content_source"]
            assert evd["word_count"] == original["context"]["word_count"]
            assert "reaction_evidence" not in evd and "item_visible_ms" not in evd
            assert display_dwell(evd, {}) == 0
            assert bool(evd.get("item_ref")) == ("item_ref" in original["context"])
            title, url = owner_browser_target(ev["kind"], ev["content"], ev["context"], {}, "Example", _PAGE)
            assert url == original["context"].get("item_url", _PAGE)
            assert title
            with pytest.raises(HubStoreError, match="must remain local"):
                store.update_raw_privacy(ev["id"], "shareable", lock=False)
        assert browser_evidence(notes[2])["item_ref"] == browser_evidence(notes[3])["item_ref"] != _ITEM
        events[2]["context"]["item_url"] += "0"
        res = client.post("/api/v2/events/batch", json={"events": events}, headers=_ORIGIN)
        assert res.status_code == 409
        assert store.get_raw(notes[2]["id"])["context"]["item_url"] == _POST


@pytest.mark.parametrize("app", [create_app, create_workbench_app])
def test_companion_note_is_readable_by_device_agents_only(tmp_path, app):
    from context_hub.delivery import external_delivery

    with closing(HubStore(tmp_path)) as store, TestClient(app(tmp_path)) as client:
        events = [_note("page"), _note("selection", 2), _note("post", 3), _note("selection", 4, in_post=True)]
        for event in events:
            event["privacy"].update(locked=True, device_bound=True)
        response = client.post("/api/v2/events/batch", json={"events": events}, headers=_ORIGIN)
        assert response.json()["created"] == 4
        rows = store.list_raw(agent=True)
        assert len(rows) == len(events)
        assert {store.get_raw(row["id"], agent=True)["content"]["text"] for row in rows} == {"Interesting detail"}
        with external_delivery():
            assert not store.list_raw(agent=True)
        first = rows[0]["id"]
        store.update_raw_privacy(first, "local_only")
        client.post("/api/v2/events/batch", json={"events": events}, headers=_ORIGIN).raise_for_status()
        assert first not in {row["id"] for row in store.list_raw(agent=True)}
        assert len(store.list_raw(agent=True)) == 3


@pytest.mark.parametrize("factory", [create_app, create_workbench_app])
def test_new_capture_receipt_is_origin_scoped_and_delete_only(tmp_path, factory):
    client = TestClient(factory(tmp_path))
    header = "X-RawMemory-Revoke-Token"
    proof = "56" * 32
    auth = {**_ORIGIN, header: proof}
    wrong = {**_ORIGIN, header: "78" * 32}
    foreign = {**auth, "Origin": "chrome-extension://" + "d" * 32}
    note = _note()
    batch = "/api/v2/events/batch"
    undo = "/api/v2/events/revoke"
    body = {"source": "browser", "connector": "browser-mv3", "source_id": note["provenance"]["source_id"]}
    # Only an initial create may issue a receipt. Re-delivery cannot claim a prior capture.
    assert client.post(batch, json={"events": [note]}, headers=auth).json()["created"] == 1
    assert client.post(batch, json={"events": [note]}, headers=wrong).json()["existing"] == 1
    hub = HubStore(tmp_path)
    assert proof not in json.dumps(list(hub.raw_log.iter_events()))
    assert proof not in json.dumps(hub.list_raw(agent=False))
    for no in (_ORIGIN, wrong, foreign, {**auth, header: "bad"}, {header: proof}):
        assert client.post(undo, json=body, headers=no).status_code == 403
    assert len(hub.list_raw(agent=False)) == 1
    assert client.post(undo, json={**body, "connector": "other"}, headers=auth).status_code == 403
    assert client.post(undo, json={**body, "source_id": "different"}, headers=auth).status_code == 403
    assert client.post("/api/v2/related", json={"url": _PAGE}, headers=auth).status_code == 403
    # Browser restart and a lost response can both trigger a retry.
    client = TestClient(factory(tmp_path))
    for _ in range(2):
        response = client.post(undo, json=body, headers=auth)
        assert response.json()["deleted"] and proof not in response.text
    assert not hub.list_raw(agent=False)
    assert client.post(batch, json={"events": [note]}, headers=auth).json()["deleted_skipped"] == 1


@pytest.mark.parametrize("factory", [create_app, create_workbench_app])
def test_replaying_a_legacy_note_does_not_create_a_deletion_receipt(tmp_path, factory):
    client = TestClient(factory(tmp_path))
    auth = {**_ORIGIN, "X-RawMemory-Revoke-Token": "ab" * 32}
    note = _note()
    batch = "/api/v2/events/batch"
    body = {"source": "browser", "connector": "browser-mv3", "source_id": note["provenance"]["source_id"]}
    assert client.post(batch, json={"events": [note]}, headers=_ORIGIN).json()["created"] == 1
    assert client.post(batch, json={"events": [note]}, headers=auth).json()["existing"] == 1
    assert client.post("/api/v2/events/revoke", json=body, headers=auth).status_code == 403
    assert client.post("/api/v2/events/revoke", json=body).json()["deleted"]


@pytest.mark.parametrize("headers", [
    {"X-RawMemory-Revoke-Token": "d1" * 32},
    {"X-RawMemory-Revoke-Token": ""},
    {"X-RawMemory-Revoke-Token": "malformed"},
    {"X-RawMemory-Extension-Token": ""},
])
@pytest.mark.parametrize("factory", [create_app, create_workbench_app])
def test_receipt_headers_never_fall_back_to_legacy_undo(factory, tmp_path, headers):
    note = _note()
    payload = {"source": "browser", "connector": "browser-mv3", "source_id": note["provenance"]["source_id"]}
    batch, revoke = "/api/v2/events/batch", "/api/v2/events/revoke"
    with TestClient(factory(tmp_path)) as client:
        posted = client.post(batch, json={"events": [note]}, headers={**_ORIGIN, **headers})
        assert posted.json()["created"] == 1
        assert client.post(batch, json={"events": [note]}, headers=_ORIGIN).json()["existing"] == 1
        assert client.post(revoke, json=payload, headers=_ORIGIN).status_code == 403
        assert client.post(revoke, json=payload, headers=headers).status_code == 403
        assert client.post(revoke, json=payload).json()["deleted"]


@pytest.mark.parametrize("factory", [create_app, create_workbench_app])
def test_legacy_undo_can_retry_a_temporary_write_failure(factory, tmp_path, monkeypatch):
    note = _note()
    payload = {"source": "browser", "connector": "browser-mv3", "source_id": note["provenance"]["source_id"]}

    def busy(*args):
        raise HubStoreError("temporarily busy", 503)

    with TestClient(factory(tmp_path)) as client:
        assert client.post("/api/v2/events/batch", json={"events": [note]}, headers=_ORIGIN).json()["created"] == 1
        with monkeypatch.context() as patch:
            patch.setattr(HubStore, "undo_recent_browser_capture", busy)
            assert client.post("/api/v2/events/revoke", json=payload, headers=_ORIGIN).status_code == 503
        assert client.post("/api/v2/events/revoke", json=payload, headers=_ORIGIN).json()["deleted"]
        assert client.post("/api/v2/events/revoke", json=payload, headers=_ORIGIN).status_code == 403


@pytest.mark.parametrize("factory", [create_app, create_workbench_app])
def test_legacy_undo_checks_exact_live_row_and_rejects_receipt_rows(factory, tmp_path):
    notes = [_note(n=i) for i in (1, 2)]
    with TestClient(factory(tmp_path)) as client, closing(HubStore(tmp_path)) as hub:
        for note, headers in zip(notes, [_ORIGIN, {**_ORIGIN, "X-RawMemory-Revoke-Token": "ab" * 32}], strict=True):
            assert client.post("/api/v2/events/batch", json={"events": [note]}, headers=headers).json()["created"] == 1
        rows = {row["provenance"]["source_id"]: row["id"] for row in hub.list_raw(agent=False)}
        old, current = (note["provenance"]["source_id"] for note in notes)
        assert hub.undo_recent_browser_capture(old, rows[current]) is None
        assert hub.undo_recent_browser_capture(current, rows[current]) is None
        assert len(hub.list_raw(agent=False)) == 2
        assert hub.delete_raw_by_source("browser", "browser-mv3", old)["deleted"]
        payload = {"source": "browser", "connector": "browser-mv3", "source_id": old}
        assert client.post("/api/v2/events/revoke", json=payload, headers=_ORIGIN).status_code == 403
        assert len(hub.list_raw(agent=False)) == 1


@pytest.mark.parametrize("factory", [create_app, create_workbench_app])
def test_timed_out_clip_cancel_only_suppresses_the_same_pending_delivery(tmp_path, factory):
    client = TestClient(factory(tmp_path))
    auth = {**_ORIGIN, "X-RawMemory-Revoke-Token": "34" * 32}
    other = {**_ORIGIN, "X-RawMemory-Revoke-Token": "75" * 32}
    batch, revoke = "/api/v2/events/batch", "/api/v2/events/revoke"
    first, second = _note(), _note(n=2)
    for note in (first, second):
        body = {"source": "browser", "connector": "browser-mv3", "source_id": note["provenance"]["source_id"]}
        # A cancellation before arrival isn't a deletion confirmation.
        assert client.post(revoke, json=body, headers=auth).status_code == 403
    response = client.post(batch, json={"events": [first]}, headers=auth).json()
    assert response["deleted_skipped"] == 1 and response["created"] == 0
    hub = HubStore(tmp_path)
    assert not hub.list_raw(agent=False) and not list(hub.raw_log.iter_events())
    # An unrelated record or a different installation must not be censored.
    assert client.post(batch, json={"events": [second]}, headers=other).json()["created"] == 1
    assert client.post(batch, json={"events": [_note(n=3)]}, headers=auth).json()["created"] == 1
    assert len(hub.list_raw(agent=False)) == 2


def test_note_domain_policy_and_batch_preflight(tmp_path):
    with closing(HubStore(tmp_path)) as store, TestClient(create_app(tmp_path)) as client:
        cfg = tmp_path / "browser_config.json"
        for rule, status in [('{"blocked_domains":["example.test"]}', 403), ("{", 503)]:
            cfg.write_text(rule)
            assert client.post("/api/v2/events", json=_note(), headers=_ORIGIN).status_code == status
        cfg.write_text("{}")
        invalid = _note("post", 2)
        invalid["context"]["item_url"] = "https://different.example.test/posts/31"
        assert client.post("/api/v2/events/batch", json={"events": [_note(), invalid]}, headers=_ORIGIN).status_code == 400
        assert not list(store.raw_log.iter_events())


@pytest.mark.parametrize("field,patch", [
    ("context", {"note_target": "object"}), ("context", {"action": "like"}),
    ("context", {"action_source": "trusted_event"}), ("context", {"capture_seq": 2}),
    ("context", {"note_target": "page"}), ("context", {"item_ref": "abc"}),
    ("context", {"content_source": "selection"}), ("context", {"content_source": "metadata"}),
    ("context", {"item_url": _POST + "?extra=1"}), ("context", {"item_url": None}),
    ("context", {"reaction": "save"}), ("context", {"item_visible_ms": 0}),
    ("context", {"content_observed_at_ms": _AT + 100}), ("context", {"truncated": 1}),
    ("content", {"title": "x" * 513}), ("content", {"text": "x" * 4097}),
    ("content", {"author": "x" * 97}), ("content", {"note": "extra"}),
    ("provenance", {"source_id": "mv3:visit#view-1"}), ("provenance", {"connector": "other"}),
])
def test_invalid_note_rejected(field, patch):
    ev = _note("post")
    ev[field].update(patch)
    with pytest.raises(HubStoreError):
        validate_capture(RawEventIn.model_validate(ev))


def test_selection_requires_text_and_complete_item_identity():
    for missing in ("item_ref", "item_url", "text"):
        ev = _note("selection", in_post=True)
        if missing == "text":
            ev["content"]["text"] = " "
        else:
            del ev["context"][missing]
        with pytest.raises(HubStoreError):
            validate_capture(RawEventIn.model_validate(ev))


@pytest.mark.parametrize("factory", [create_app, create_workbench_app])
def test_legacy_undo_expires_when_owner_changes_original_row(tmp_path, factory):
    note = _note()
    payload = {"source": "browser", "connector": "browser-mv3", "source_id": note["provenance"]["source_id"]}
    with TestClient(factory(tmp_path)) as client, closing(HubStore(tmp_path)) as hub:
        assert client.post("/api/v2/events/batch", json={"events": [note]}, headers=_ORIGIN).json()["created"] == 1
        raw_id = hub.list_raw(agent=False)[0]["id"]
        hub.update_raw_privacy(raw_id, "local_only")
        assert client.post("/api/v2/events/revoke", json=payload, headers=_ORIGIN).status_code == 403
        assert hub.get_raw(raw_id, agent=False)["id"] == raw_id
        assert not hub.list_raw(agent=True)


def test_standalone_single_browser_delivery_accepts_same_receipt_as_batch(tmp_path):
    note = _note()
    auth = {**_ORIGIN, "X-RawMemory-Revoke-Token": "2c" * 32}
    payload = {"source": "browser", "connector": "browser-mv3", "source_id": note["provenance"]["source_id"]}
    with TestClient(create_app(tmp_path)) as client:
        for path in ("/api/v2/events", "/api/v2/events/batch", "/api/v2/events/revoke"):
            preflight = client.options(path, headers={
                **_ORIGIN,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type,x-rawmemory-revoke-token",
            })
            assert preflight.status_code == 200
            assert "x-rawmemory-revoke-token" in preflight.headers["access-control-allow-headers"].lower()
        assert client.post("/api/v2/events", json=note, headers=auth).json()["status"] == "created"
        assert client.post("/api/v2/events/revoke", json=payload, headers=_ORIGIN).status_code == 403
        assert client.post("/api/v2/events/revoke", json=payload, headers=auth).json()["deleted"]
        assert client.post("/api/v2/events/revoke", json=payload, headers=auth).json()["deleted"]


@pytest.mark.parametrize("factory", [create_app, create_workbench_app])
def test_original_receipt_can_retry_after_a_temporary_store_failure(tmp_path, factory, monkeypatch):
    note = _note()
    headers = {**_ORIGIN, "X-RawMemory-Revoke-Token": "7d" * 32}
    payload = {"source": "browser", "connector": "browser-mv3", "source_id": note["provenance"]["source_id"]}

    def busy(*args):
        raise HubStoreError("temporarily busy", 503)

    with TestClient(factory(tmp_path)) as client:
        assert client.post("/api/v2/events/batch", json={"events": [note]}, headers=headers).json()["created"] == 1
        with monkeypatch.context() as patch:
            patch.setattr(HubStore, "undo_browser_capture", busy)
            assert client.post("/api/v2/events/revoke", json=payload, headers=headers).status_code == 503
        assert client.post("/api/v2/events/revoke", json=payload, headers=headers).json()["deleted"]
