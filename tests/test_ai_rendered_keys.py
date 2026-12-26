"""Rendered row / question-group keys never establish native message identity."""

import pytest
from fastapi.testclient import TestClient

from context_collectors.ai_chat.web_capture import WebObservation, save_turns, web_events, web_proof
from context_eval.workbench import create_workbench_app
from context_hub.store import HubStore

TIME = 1740000000000
BASE = "/api/channels/ai_chat/"
CAPTURE = "/api/v2/ai-chat/capture"
EXT = "d" * 32
HEAD = {"origin": "chrome-extension://" + EXT}
UUID = "A" * 8 + "-1111-2222-3333-" + "b" * 12
SHORT = "aB" * 10
GROUP = "7" * 32 + "-sample01"


def turn(key=UUID, i=0, text="Repeat", **extra):
    row = dict(index=i, role="user", text=text) | extra
    if key is not None:
        row["rendered_key"] = key
    return row


def message(*turns, provider="kimi", now=TIME):
    return dict(
        provider=provider,
        host="www.kimi.com" if provider == "kimi" else "www.qianwen.com",
        session="sample",
        observed_at=now,
        incomplete=True,
        turns=list(turns),
    )


def save(store, *turns, **kwargs):
    data = WebObservation.model_validate(message(*turns, **kwargs))
    return save_turns(store, web_events(data))


def rebuild(store, root):
    store.close()
    for suffix in ("", "-wal", "-shm"):
        (root / f"hub.sqlite3{suffix}").unlink(missing_ok=True)
    rebuilt = HubStore(root)
    rebuilt.rebuild_from_l0()
    return rebuilt


@pytest.mark.parametrize("history", [False, True])
def test_capture_contract_and_no_partial_write(tmp_path, history):
    client = TestClient(create_workbench_app(tmp_path, enable_plugin_scheduler=False))
    assert client.post(BASE + "extension", json={"extension_id": EXT}).is_success

    def send(data):
        return client.post(CAPTURE, headers=HEAD, json={**data, "history": history})

    for bad, status in (
        [(message(turn(), turn(value, 1)), 422) for value in ("", True, 0, "x" * 42)]
        + [
            (message(turn(), turn(value, 1)), 400)
            for value in (UUID + "\n", "x" * 19 + "!", UUID.replace("A", "Z"), GROUP)
        ]
        + [
            (message(turn(id="native")), 400),
            (message(turn(pair="0" * 16)), 400),
            (message(turn(rendered_index=0)), 400),
            (message(turn()) | dict(host="chatgpt.com", provider="chatgpt"), 400),
            (message(turn(), provider="qwen"), 400),
            (message(turn(GROUP), provider="qwen") | dict(host="chat.qwen.ai"), 400),
            (message(turn(GROUP.replace("7", "Z")), provider="qwen"), 400),
            (message(turn(), turn(i=1)), 409),
        ]
    ):
        result = send(bad)
        assert result.status_code == status, result.text
        assert "Repeat" not in result.text
    assert client.get(BASE + "sessions").json()["total_turns"] == 0
    assert send(message(turn(), turn(SHORT, 1, role="assistant"))).is_success
    assert send(message(turn(GROUP), turn(GROUP, 1, role="assistant"), provider="qwen")).is_success
    for name in ["kimi", "qwen"]:
        rows = client.get(BASE + f"session/web~{name}~sample/turns").json()["turns"]
        assert [r["role"] for r in rows] == ["user", "assistant"]
        assert all(t["identity_source"] == "rendered_key" for t in rows)
        assert all(t["timestamp_status"] == "observed_only" for t in rows)
        assert all(t["history"] is history for t in rows)


@pytest.mark.parametrize("provider,key", [("kimi", UUID), ("kimi", SHORT), ("qwen", GROUP)])
def test_role_text_session_and_slot_independence(tmp_path, provider, key):
    store = HubStore(tmp_path)
    assert save(store, turn(key), provider=provider) == {"created": 1}
    assert save(store, turn(key), provider=provider, now=TIME + 1) == {"existing": 1}
    assert save(store, turn(key, text="Revised"), provider=provider) == {"created": 1}
    assert save(store, turn(key, role="assistant"), provider=provider) == {"created": 1}
    assert save(store, turn(None, id=key), provider=provider) == {"created": 1}
    other = WebObservation.model_validate(
        message(turn(key), provider=provider) | dict(session="next")
    )
    assert save_turns(store, web_events(other)) == {"created": 1}
    store = rebuild(store, tmp_path)
    rows = store.list_raw(agent=False)
    assert len(rows) == len(store.list_raw(agent=True)) == 5
    for record in rows:
        assert record["privacy"]["tier"] == "shareable" and record["privacy"]["device_bound"]
        ctx = record["context"]
        if ctx["identity_source"] == "rendered_key":
            assert web_proof(ctx)["web_message_id"] is None
            assert web_proof(ctx)["web_timestamp_ms"] is None
            assert "~" in ctx["message_id"]
    store.close()


def test_partial_windows_anchor_repeated_text_and_preserve_order(tmp_path):
    client = TestClient(create_workbench_app(tmp_path, enable_plugin_scheduler=False))
    assert client.post(BASE + "extension", json={"extension_id": EXT}).is_success
    for t, keys in enumerate(["bc", "cd", "ab", "cde", "bc"]):
        batch = message(
            *(turn(k * 20, i, k if k not in "ac" else "Again") for i, k in enumerate(keys)),
            now=TIME + t,
        )
        assert client.post(CAPTURE, headers=HEAD, json=batch).is_success
    result = client.get(BASE + "session/web~kimi~sample/turns").json()["turns"]
    assert [t["body_text"] for t in result] == ["Again", "b", "Again", "d", "e"]


@pytest.mark.parametrize("delay", [-1, 0, 1])
def test_upgrade_and_withdraw_legacy_row(tmp_path, delay):
    store = HubStore(tmp_path)
    assert save(store, turn(None)) == {"created": 1}
    (old,) = store.list_raw(agent=False)
    assert save(store, turn(), turn(SHORT, 1, occurrence=1), now=TIME + delay) == {
        "aligned": 1,
        "updated": 1,
        "created": 1,
    }
    upgraded = store.get_raw(old["id"])
    assert upgraded["context"]["identity_source"] == "rendered_key"
    assert upgraded["t_start"] == TIME
    assert save(store, turn(None), now=TIME + 2) == {"existing": 1}
    store = rebuild(store, tmp_path)
    assert save(store, turn(), now=TIME + 3) == {"existing": 1}
    store.delete_raw(old["id"])
    for i in range(2):
        if i:
            store = rebuild(store, tmp_path)
        assert save(store, turn()) == {"deleted_skipped": 1}
        assert save(store, turn(None)) == {"deleted_skipped": 1}
        assert save(store, turn(SHORT, 1)) == {"existing": 1}
    store.close()


def test_withdrawals_in_either_direction(tmp_path):
    store = HubStore(tmp_path)
    assert save(store, turn()) == {"created": 1}
    assert save(store, turn(None), now=TIME + 1) == {"existing": 1}
    store.delete_raw(store.list_raw(agent=False)[0]["id"])
    for i in range(2):
        if i:
            store = rebuild(store, tmp_path)
        assert save(store, turn(None, occurrence=2)) == {"deleted_skipped": 1}
        assert save(store, turn()) == {"deleted_skipped": 1}
    # A genuine repeat with a different row key must remain eligible.
    assert save(store, turn(SHORT)) == {"created": 1}
    legacy = turn(None, 1, text="Old")
    assert save(store, legacy) == {"created": 1}
    old = next(r for r in store.list_raw(agent=False) if r["content"]["text"] == "Old")
    store.delete_raw(old["id"])
    assert save(store, turn(UUID, 1, text="Old")) == {"deleted_skipped": 1}
    store = rebuild(store, tmp_path)
    assert save(store, turn(UUID, 1, text="Old")) == {"deleted_skipped": 1}
    assert len(store.list_raw(agent=False)) == 1
    store.close()


def test_partial_replay_cannot_replace_complete_position(tmp_path):
    store = HubStore(tmp_path)
    full = WebObservation.model_validate(message(turn(), turn(SHORT, 1)) | dict(incomplete=False))
    assert save_turns(store, web_events(full)) == {"created": 2}
    assert save(store, turn(SHORT), now=TIME + 1) == {"existing": 1}
    rows = store.list_raw(agent=False)
    assert sorted(t["context"]["turn_index"] for t in rows) == [0, 1]
    assert not any(t["context"]["incomplete"] for t in rows)
    store.close()


def test_upgrading_complete_legacy_row_keeps_complete_position(tmp_path):
    store = HubStore(tmp_path)
    full = WebObservation.model_validate(message(turn(None, 4)) | dict(incomplete=False))
    assert save_turns(store, web_events(full)) == {"created": 1}
    assert save(store, turn(i=4), now=TIME + 1) == {"aligned": 1, "updated": 1}
    store = rebuild(store, tmp_path)
    assert save(store, turn(), now=TIME + 2) == {"existing": 1}
    (record,) = store.list_raw(agent=False)
    context = record["context"]
    assert context["identity_source"] == "rendered_key"
    assert context.get("web_position", context["turn_index"]) == 4
    assert not context["incomplete"]
    store.close()
