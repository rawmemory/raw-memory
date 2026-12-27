"""Active backfills and live captures must share identity and withdrawal rules."""

import pytest
from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_hub.store import HubStore

TIME = 1740000000000
BASE = "/api/channels/ai_chat/"
CAPTURE = "/api/v2/ai-chat/capture"
EXT = "d" * 32
HEAD = {"origin": "chrome-extension://" + EXT}


def identity(scheme, i):
    if scheme == "rendered_position":
        # One row has no final answer. Never renumber a later turn to fill the gap.
        return {"rendered_index": i + int(i >= 2)}
    if scheme == "kimi":
        return {"rendered_key": f"{i:020d}"}
    if scheme == "qwen":
        return {"rendered_key": f"{i // 2:032x}-sample01"}
    if scheme == "rendered_pair":
        return {"pair": f"{i // 2:016x}"}
    if scheme == "native":
        return {"id": f"message-{i}"}
    return {}


@pytest.mark.parametrize(
    "provider,host,scheme",
    [
        ("kimi", "www.kimi.com", "kimi"),
        ("qwen", "www.qianwen.com", "qwen"),
        ("yuanbao", "yuanbao.tencent.com", "rendered_position"),
        ("gemini-web", "gemini.google.com", "rendered_pair"),
        ("doubao", "www.doubao.com", "native"),
        ("deepseek-web", "chat.deepseek.com", "content_occurrence"),
        ("claude-web", "claude.ai", "native"),
    ],
)
def test_history_and_live_overlap_survives_replay_and_withdrawal(tmp_path, provider, host, scheme):
    owner = TestClient(create_workbench_app(tmp_path, enable_plugin_scheduler=False))
    route = BASE + f"session/web~{provider}~fixture/turns"
    turns = []
    for i in range(4):
        fields = identity(scheme, i)
        turns.append(
            dict(
                index=fields.get("rendered_index", i),
                role="assistant" if i % 2 else "user",
                occurrence=i // 2,
                text="Reply" if i % 2 else "Repeat",
                **fields,
            )
        )
    batch = dict(provider=provider, host=host, session="fixture", observed_at=TIME)
    history = dict(batch, turns=turns, history=True, incomplete=scheme == "rendered_position")
    assert owner.post(CAPTURE, headers=HEAD, json=history).status_code == 403
    assert owner.post(BASE + "extension", json={"extension_id": EXT}).is_success

    def send(payload):
        return owner.post(CAPTURE, headers=HEAD, json=payload).json()

    # A live window uses local offsets unless a position was supplied by the page.
    # Without stable IDs, use a prefix to avoid assuming a synthetic identity.
    live = turns[:2] if scheme == "content_occurrence" else turns[2:]
    window = dict(
        batch,
        turns=[dict(t, index=t.get("rendered_index", i), occurrence=0) for i, t in enumerate(live)],
        incomplete=True,
    )
    assert send(window) == {"accepted": 2, "filtered": 0}
    seen = owner.get(route).json()["turns"]
    # A batch boundary may split one question/answer pair. Deliver the tail
    # first, then retry as one packet after a newer, smaller passive snapshot.
    for payload in [
        dict(history, turns=turns[3:]),
        dict(history, turns=turns[:3]),
        dict(window, observed_at=TIME + 1),
        history,
    ]:
        assert send(payload) == {"accepted": len(payload["turns"]), "filtered": 0}
    rows = owner.get(route).json()["turns"]
    assert [r["turn_index"] for r in rows] == [t["index"] for t in turns]
    assert [r["body_text"] for r in rows] == [t["text"] for t in turns]
    assert all(t["history"] and t["incomplete"] == history["incomplete"] for t in rows)
    expected = "rendered_key" if scheme in ("kimi", "qwen") else scheme
    assert all(
        t["identity_source"] == expected and t["timestamp_status"] == "observed_only" for t in rows
    )
    ids = [r["id"] for r in rows]
    assert len(set(ids)) == 4
    assert [t["id"] for t in seen] == (ids[:2] if scheme == "content_occurrence" else ids[2:])
    store = HubStore(tmp_path)
    try:
        assert {r["id"] for r in store.list_raw(agent=True)} == set(ids)
        assert all(store.get_raw(key)["privacy"]["device_bound"] for key in ids)
        store.delete_raw(seen[0]["id"])
        store.rebuild_from_l0()
        assert send(history) == {"accepted": 4, "filtered": 1}
        assert send(window) == {"accepted": 2, "filtered": 0}
        remaining = owner.get(route).json()["turns"]
        assert [t["id"] for t in remaining] == [key for key in ids if key != seen[0]["id"]]
        assert all(t["history"] and t["privacy_tier"] == "shareable" for t in remaining)
        assert {r["id"] for r in store.list_raw(agent=True)} == set(ids) - {seen[0]["id"]}
    finally:
        store.close()
