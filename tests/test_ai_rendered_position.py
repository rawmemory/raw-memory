"""Rendered positions are scoped to the observed answer, never native IDs."""

import pytest
from fastapi.testclient import TestClient

from context_collectors.ai_chat.web_capture import WebObservation, save_turns, web_events, web_proof
from context_eval.workbench import create_workbench_app
from context_hub.store import HubStore

TIME = 1740000000000
BASE = "/api/channels/ai_chat/"
CAPTURE = "/api/v2/ai-chat/capture"
EXT = "b" * 32
HEAD = {"origin": "chrome-extension://" + EXT}


def row(i=0, text="Again", role="user", **extra):
    return dict(index=i, rendered_index=i, text=text, role=role) | extra


def message(*turns, now=TIME):
    return dict(
        provider="yuanbao",
        host="yuanbao.tencent.com",
        session="sample",
        observed_at=now,
        incomplete=True,
        turns=list(turns),
    )


def save(store, *turns, now=TIME):
    observation = WebObservation.model_validate(message(*turns, now=now))
    return save_turns(store, web_events(observation))


def rebuild(store, root):
    store.close()
    for suffix in ("", "-wal", "-shm"):
        (root / f"hub.sqlite3{suffix}").unlink(missing_ok=True)
    rebuilt = HubStore(root)
    rebuilt.rebuild_from_l0()
    return rebuilt


@pytest.mark.parametrize("history", [False, True])
def test_extension_rejects_invalid_positions_before_writing(tmp_path, history):
    owner = TestClient(create_workbench_app(tmp_path, enable_plugin_scheduler=False))
    assert owner.post(BASE + "extension", json={"extension_id": EXT}).status_code == 200
    for bad, status in [
        (message(row(rendered_index=v)), 422) for v in (True, 0.0, "0", -1, 10_000_001)
    ] + [
        (message(row(id="a")), 400),
        (message(row(pair="1" * 16)), 400),
        (message(row(), row(1, rendered_index=0)), 400),
        (message(row()) | dict(provider="kimi", host="kimi.com"), 400),
        (message(row(), row(text="Another")), 409),
    ]:
        result = owner.post(CAPTURE, headers=HEAD, json={**bad, "history": history})
        assert result.status_code == status, result.text
        assert "Again" not in result.text
    assert owner.get(BASE + "sessions").json()["total_turns"] == 0
    valid = message(row(), row(10_000_000)) | dict(history=history)
    assert owner.post(CAPTURE, headers=HEAD, json=valid).status_code == 200
    data = owner.get(BASE + "session/web~yuanbao~sample/turns").json()
    assert len(data["turns"]) == 2
    assert all(r["identity_source"] == "rendered_position" for r in data["turns"])
    assert all(t["history"] is history for t in data["turns"])


def test_partial_views_repeated_text_overlapping_windows_and_branches(tmp_path):
    store = HubStore(tmp_path)
    assert save(store, row(2)) == {"created": 1}
    assert save(store, row(), row(2, occurrence=1), now=TIME + 1) == {"created": 1, "existing": 1}
    assert save(store, row(2), now=TIME + 2) == {"existing": 1}
    assert save(store, row(2, role="assistant")) == {"created": 1}
    assert save(store, row(2, text="Alternative", role="assistant")) == {"created": 1}
    records = store.list_raw(agent=False)
    assert len(records) == len(store.list_raw(agent=True)) == 4
    assert {
        (r["context"]["turn_index"], r["context"]["role"], r["content"]["text"]) for r in records
    } == {
        (0, "user", "Again"),
        (2, "user", "Again"),
        (2, "assistant", "Again"),
        (2, "assistant", "Alternative"),
    }
    for r in records:
        assert r["privacy"]["device_bound"] and r["privacy"]["tier"] == "shareable"
        assert r["context"]["identity_source"] == "rendered_position"
        proof = web_proof(r["context"])
        assert proof["web_observed"] and proof["web_message_id"] is None
        assert (
            proof["web_timestamp_status"] == "observed_only" and proof["web_timestamp_ms"] is None
        )
    store = rebuild(store, tmp_path)
    assert save(store, row(2), now=TIME + 3) == {"existing": 1}
    assert len(store.list_raw(agent=False)) == 4
    store.close()


@pytest.mark.parametrize("delay", [-1, 0, 1])
def test_upgrade_same_position_only_and_withdraw_both_keys(tmp_path, delay):
    store = HubStore(tmp_path)
    legacy = row()
    legacy.pop("rendered_index")
    assert save(store, legacy) == {"created": 1}
    old = store.list_raw(agent=False)[0]
    assert save(store, row(), row(2, occurrence=1), now=TIME + delay) == {
        "aligned": 1,
        "updated": 1,
        "created": 1,
    }
    upgraded = store.get_raw(old["id"])
    assert upgraded["context"]["identity_source"] == "rendered_position"
    assert upgraded["t_start"] == old["t_start"]
    assert save(store, legacy, now=TIME + 2) == {"existing": 1}
    assert save(store, row(), now=TIME + 3) == {"existing": 1}
    store.delete_raw(old["id"])
    assert save(store, row(), now=TIME + 4) == {"deleted_skipped": 1}
    store = rebuild(store, tmp_path)
    assert save(store, row(), now=TIME + 5) == {"deleted_skipped": 1}
    assert save(store, legacy, now=TIME + 5) == {"deleted_skipped": 1}
    assert save(store, row(2), now=TIME + 5) == {"existing": 1}
    assert len(store.list_raw(agent=False)) == 1
    store.close()


def test_legacy_tombstone_blocks_upgrade_including_raw_only_restore(tmp_path):
    store = HubStore(tmp_path)
    legacy = row(4, occurrence=2)
    legacy.pop("rendered_index")
    assert save(store, legacy) == {"created": 1}
    store.delete_raw(store.list_raw(agent=False)[0]["id"])
    assert save(store, row(4, occurrence=2)) == {"deleted_skipped": 1}
    store = rebuild(store, tmp_path)
    assert save(store, row(4, occurrence=2)) == {"deleted_skipped": 1}
    assert not store.list_raw(agent=False)
    store.close()


def test_delayed_old_client_cannot_duplicate_or_restore_rendered_turn(tmp_path):
    store = HubStore(tmp_path)
    first = row(3)
    legacy = first.copy()
    legacy.pop("rendered_index")
    assert save(store, first) == {"created": 1}
    assert save(store, legacy, now=TIME - 1) == {"existing": 1}
    (original,) = store.list_raw(agent=False)
    assert original["context"]["identity_source"] == "rendered_position"
    store.delete_raw(original["id"])
    assert save(store, legacy) == {"deleted_skipped": 1}
    store = rebuild(store, tmp_path)
    assert save(store, legacy) == {"deleted_skipped": 1}
    assert save(store, first) == {"deleted_skipped": 1}
    assert not store.list_raw(agent=False)
    store.close()
