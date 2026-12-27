"""Time provenance survives late webpage observations, archive joins and L0 replay."""

import hashlib

import pytest
from fastapi.testclient import TestClient

from context_collectors.ai_chat.archive import parse_archive_data
from context_collectors.ai_chat.web_capture import WebObservation, save_turns, web_events, web_proof
from context_eval.workbench import create_workbench_app
from context_hub.store import HubStore

SENT = 1_700_000_000_000
SEEN = SENT + 3 * 86_400_000
TURN = dict(role="user", id="prompt", index=4, text="Synthetic web text")
BATCH = dict(provider="chatgpt", host="chatgpt.com", session="fixture", incomplete=False)


def capture(store, *, seen=SEEN, history=True, incomplete=False, **fields):
    batch = dict(BATCH, observed_at=seen, history=history, incomplete=incomplete)
    return save_turns(store, web_events(WebObservation(**batch, turns=[TURN | fields])))


def archive(store, *, dated):
    message = {
        "id": "prompt",
        "author": {"role": "user"},
        "content": {"content_type": "text", "parts": ["Synthetic archive text"]},
    }
    if dated:
        message["create_time"] = (SENT + 5000) / 1000
    data = {
        "conversation_id": "fixture",
        "current_node": "prompt",
        "mapping": {"prompt": {"message": message}},
    }
    return save_turns(store, parse_archive_data([data]).events)


def replay(store, root):
    store.close()
    for suffix in ("", "-wal", "-shm"):
        (root / f"hub.sqlite3{suffix}").unlink(missing_ok=True)
    rebuilt = HubStore(root)
    rebuilt.rebuild_from_l0()
    return rebuilt


def test_capture_rejects_incoherent_time_and_accepts_conflict_without_timestamp(tmp_path):
    base = "/api/channels/ai_chat/"
    extension = "a" * 32
    with TestClient(create_workbench_app(tmp_path, enable_plugin_scheduler=False)) as client:
        assert client.post(base + "extension", json={"extension_id": extension}).is_success

        def post(**fields):
            return client.post(
                "/api/v2/ai-chat/capture",
                headers={"origin": "chrome-extension://" + extension},
                json=dict(BATCH, observed_at=SEEN, turns=[TURN | fields]),
            )

        for invalid in [
            dict(at=SENT, time_source="page"),
            dict(time_source="rendered"),
            dict(at=SENT, time_conflict=True),
            dict(time_conflict="true"),
            dict(time_conflict=True, time_source="dom"),
            dict(at=SENT // 1000, time_source="dom"),
        ]:
            assert post(**invalid).status_code == 422
        assert post(at=SEEN + 300_001, time_source="dom").status_code == 400
        assert post(time_conflict=True).is_success
        assert post(at=SENT, time_source="dom").is_success
        result = client.get(base + "session/web~chatgpt~fixture/turns").json()
        (row,) = result["turns"]
        assert row["timestamp_status"] == "conflict" and row["t_start"] == SEEN


def test_delayed_provenance_upgrade_and_conflict_are_replay_safe(tmp_path):
    store = HubStore(tmp_path)
    assert capture(store) == {"created": 1}
    (first,) = store.list_raw(agent=False)
    assert web_proof(first["context"])["web_timestamp_ms"] is None
    assert capture(store, seen=SEEN - 1, history=False, at=SENT) == {"updated": 1}
    row = store.get_raw(first["id"])
    assert row["t_start"] == SENT and row["context"]["timestamp_source"] == "web_legacy"
    # Only the provenance changes here. This must still create an L0 revision.
    assert capture(store, at=SENT, time_source="rendered") == {"updated": 1}
    store = replay(store, tmp_path)
    row = store.get_raw(first["id"])
    assert row["context"]["timestamp_source"] == "web_rendered"
    assert row["context"]["first_observed_ms"] == SEEN and row["context"]["history"]
    assert capture(store, at=SENT + 1000, time_source="dom") == {"updated": 1}
    assert capture(store, at=SENT, time_source="rendered") == {"existing": 1}
    assert capture(store, seen=SEEN + 2, text="Revised web text") == {"updated": 1}
    row = store.get_raw(first["id"])
    assert row["context"]["timestamp_source"] == "web_dom"
    assert row["t_start"] == SENT + 1000
    assert capture(store, seen=SEEN - 2, history=False, at=SENT - 1) == {"updated": 1}
    assert capture(store, at=SENT) == {"existing": 1}
    store = replay(store, tmp_path)
    (row,) = store.list_raw(agent=False)
    assert row["id"] == first["id"] and row["t_start"] == SEEN
    assert row["context"]["timestamp_status"] == "conflict"
    assert web_proof(row["context"])["web_timestamp_ms"] is None
    assert row["content"]["text"] == "Revised web text"
    assert len(store.list_raw(agent=True)) == 1 and row["privacy"]["device_bound"]
    store.delete_raw(row["id"])
    store = replay(store, tmp_path)
    assert capture(store, at=SENT, time_source="dom") == {"deleted_skipped": 1}
    assert archive(store, dated=True) == {"deleted_skipped": 1}
    assert not store.list_raw(agent=False)
    store.close()


@pytest.mark.parametrize("archive_first", [False, True])
@pytest.mark.parametrize("dated", [False, True])
def test_web_evidence_remains_independent_of_archive(tmp_path, archive_first, dated):
    store = HubStore(tmp_path)
    if archive_first:
        archive(store, dated=dated)
    capture(store)
    archive(store, dated=dated)
    assert capture(store, at=SENT, time_source="rendered") == {"updated": 1}
    assert archive(store, dated=dated) == {"existing": 1}
    (row,) = store.list_raw(agent=False)
    assert row["t_start"] == (SENT + 5000 if dated else SENT)
    assert row["context"]["timestamp_source"] == ("message" if dated else "web_rendered")
    assert row["context"]["web_timestamp_ms"] == SENT
    assert capture(
        store, history=False, seen=SEEN + 1, truncated=True, text="Part", time_conflict=True
    ) == {"updated": 1}
    assert capture(store, at=SENT, time_source="rendered") == {"existing": 1}
    assert archive(store, dated=dated) == {"existing": 1}
    store = replay(store, tmp_path)
    (row,) = store.list_raw(agent=False)
    ctx = row["context"]
    assert ctx["capture_method"] == "archive" and row["content"]["text"] == "Synthetic archive text"
    assert ctx["timestamp_status"] == ("recorded" if dated else "conflict")
    assert row["t_start"] == (SENT + 5000 if dated else SEEN)
    assert ctx["web_timestamp_status"] == "conflict" and ctx["web_timestamp_ms"] is None
    assert ctx["web_source_hash"] == hashlib.sha256(TURN["text"].encode()).hexdigest()
    assert ctx["web_turn_index"] == 4 and ctx["web_truncated"] is False
    assert archive(store, dated=False) == {"existing": 1}
    store.close()


def test_partial_live_retry_keeps_native_absolute_position_and_can_add_time(tmp_path):
    store = HubStore(tmp_path)
    assert capture(store, history=False) == {"created": 1}
    partial = dict(history=False, incomplete=True, index=0)
    assert capture(store, seen=SEEN + 1, **partial) == {"existing": 1}
    assert capture(store, seen=SEEN + 2, at=SENT, **partial) == {"updated": 1}
    store = replay(store, tmp_path)
    (row,) = store.list_raw(agent=False)
    assert row["t_start"] == SENT and row["context"]["first_observed_ms"] == SEEN
    assert web_proof(row["context"])["web_turn_index"] == TURN["index"]
    assert not row["context"]["incomplete"] and not row["context"]["history"]
    store.close()


def test_delayed_history_cannot_rollback_archived_web_snapshot(tmp_path):
    store = HubStore(tmp_path)
    archive(store, dated=True)
    assert capture(store, history=False) == {"updated": 1}
    assert capture(store, seen=SEEN - 2, text="Earlier") == {"existing": 1}
    # An older history agreeing on the body can improve position evidence.
    assert capture(store, seen=SEEN - 2) == {"updated": 1}
    store = replay(store, tmp_path)
    assert capture(store, seen=SEEN - 1, text="Stale update") == {"existing": 1}
    (row,) = store.list_raw(agent=False)
    proof = web_proof(row["context"])
    assert proof["web_history"] and proof["web_observed_at_ms"] == SEEN
    assert proof["web_source_hash"] == hashlib.sha256(TURN["text"].encode()).hexdigest()
    assert row["content"]["text"] == "Synthetic archive text"
    store.close()


@pytest.mark.parametrize("full_first", [False, True])
def test_equal_epoch_full_reply_outranks_truncation(tmp_path, full_first):
    store = HubStore(tmp_path)
    partial = dict(truncated=True, text="Synthetic")
    for fields in [{}, partial] if full_first else [partial, {}]:
        capture(store, history=False, **fields)
    store = replay(store, tmp_path)
    (row,) = store.list_raw(agent=False)
    assert row["content"]["text"] == TURN["text"]
    assert not row["context"]["truncated"]
    store.close()


@pytest.mark.parametrize("delay", [-1, 0, 1])
@pytest.mark.parametrize("identity", ["native", "rendered_pair"])
def test_weak_then_stable_key_cannot_be_lost_on_retry_or_raw_only_replay(tmp_path, delay, identity):
    provider, host, strong = (
        ("doubao", "doubao.com", {"id": "stable"})
        if identity == "native"
        else ("gemini-web", "gemini.google.com", {"pair": "064fde92a42190b0"})
    )

    def deliver(delta, **fields):
        batch = dict(BATCH, provider=provider, host=host, observed_at=SEEN + delta)
        turn = dict(TURN, id=None) | fields
        return save_turns(store, web_events(WebObservation(**batch, turns=[turn])))

    store = HubStore(tmp_path)
    assert deliver(0) == {"created": 1}
    assert deliver(delay, **strong) == {"aligned": 1, "updated": 1}
    assert deliver(2) == {"existing": 1}
    store = replay(store, tmp_path)
    (row,) = store.list_raw(agent=False)
    assert row["context"]["identity_source"] == identity
    assert bool(web_proof(row["context"])["web_message_id"]) == (identity == "native")
    assert deliver(3, **strong) == {"existing": 1}
    store.delete_raw(row["id"])
    store = replay(store, tmp_path)
    assert deliver(4, **strong) == {"deleted_skipped": 1}
    assert deliver(5) == {"deleted_skipped": 1}
    assert not store.list_raw(agent=False)
    store.close()


def test_partial_window_cannot_supply_an_absolute_archive_index(tmp_path):
    store = HubStore(tmp_path)
    archive(store, dated=True)
    capture(store, history=False, incomplete=True, truncated=True)
    (row,) = store.list_raw(agent=False)
    assert row["context"]["web_turn_index"] is None and row["context"]["web_truncated"]
    assert capture(store, seen=SEEN + 1) == {"updated": 1}
    (row,) = store.list_raw(agent=False)
    assert row["context"]["web_turn_index"] == 4 and not row["context"]["web_truncated"]
    store.close()


def test_legacy_archive_observation_survives_a_missing_timestamp_import(tmp_path):
    store = HubStore(tmp_path)
    old = parse_archive_data(
        [
            {
                "conversation_id": "fixture",
                "current_node": "prompt",
                "mapping": {
                    "prompt": {
                        "message": {
                            "id": "prompt",
                            "author": {"role": "user"},
                            "content": {"content_type": "text", "parts": ["Old text"]},
                        }
                    }
                },
            }
        ]
    ).events[0]
    old.t_start = old.t_end = SEEN
    old.context.update(
        timestamp_status="observed_only",
        timestamp_source="web_dom",
        web_observed=True,
        web_message_id="prompt",
        web_timestamp_status="observed_only",
        web_timestamp_ms=None,
    )
    save_turns(store, [old])
    archive(store, dated=False)
    (row,) = store.list_raw(agent=False)
    assert row["t_start"] == SEEN and row["context"]["timestamp_source"] == "observed"
    assert row["context"]["web_timestamp_ms"] is None
    assert row["context"]["web_source_hash"] is None
    assert capture(store, at=SENT, time_source="dom") == {"updated": 1}
    assert store.get_raw(row["id"])["t_start"] == SENT
    store.close()


@pytest.mark.parametrize("history", [False, True])
def test_repeat_receipt_fences_out_of_order_edits_after_restart(tmp_path, history):
    store = HubStore(tmp_path)
    assert capture(store, history=history) == {"created": 1}
    assert capture(store, history=history, seen=SEEN + 3) == {"existing": 1}
    assert capture(store, history=history, seen=SEEN + 1) == {"existing": 1}
    store.close()
    store = HubStore(tmp_path)
    assert capture(store, history=history, seen=SEEN + 2, text="Older edit") == {"existing": 1}
    assert capture(store, history=history, seen=SEEN + 3, text="Ambiguous") == {"conflicts": 1}
    (row,) = store.list_raw(agent=False)
    assert row["content"]["text"] == TURN["text"]
    assert row["context"]["capture_revision"] == 1
    assert row["t_start"] == row["context"]["first_observed_ms"] == SEEN
    assert capture(store, history=history, seen=SEEN + 4, text="Final edit") == {"updated": 1}
    store = replay(store, tmp_path)
    (row,) = store.list_raw(agent=False)
    assert row["content"]["text"] == "Final edit"
    assert row["context"]["capture_revision"] == 2
    store.close()
