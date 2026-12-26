"""Delivery races use a synchronous fake, never the local user's CLI."""

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_hub.context_changes import digest
from context_hub.models import now_ms
from context_hub.session_host import Anchor, Receipt, Target, Unavailable
from context_hub.store import HubStore, HubStoreError
from context_hub.todo_board import Mutation, TodoBoard
from context_hub.todo_dispatch import Handoffs

A = "10000000-1000-4000-8000-000000000001"
B = "10000000-1000-4000-8000-000000000002"
C = "10000000-1000-4000-8000-000000000003"
D = "10000000-1000-4000-8000-000000000004"


class FakeHost:
    provider = "fixture"
    connector = "chat-history/fixture"

    def __init__(self):
        self.stamp = "generation_1"
        self.calls = []
        self.state = "returned"
        self.output = "Do kites remember the sea?"
        self.callback = None
        self.ready = True

    def new_anchor(self, project):
        return Anchor(
            self.provider, self.connector, "", "/sample/new", "local", project, "isolated"
        )

    def prepare(self, anchor, *, fresh=False):
        if not self.ready:
            raise Unavailable("host_unavailable")
        if anchor.child or anchor.device != "local":
            raise Unavailable("restricted")
        return Target(anchor, fresh, self.stamp, "Fixture")

    def deliver(self, target, dispatch, prompt, progress):
        thread = target.thread or D
        self.calls.append((thread, dispatch, prompt))
        if self.state == "missing_ack":
            return Receipt(dispatch, thread, "returned", False, artifact=self.output)
        if self.state == "timeout_early":
            return Receipt(dispatch, thread, "unknown", False, "timeout")
        assert progress("accepted", thread)
        assert progress("running", thread)
        if self.callback:
            self.callback()
        if self.state == "unknown":
            return Receipt(dispatch, thread, "unknown", True, "timeout")
        if self.state == "wrong":
            return Receipt(dispatch, B, "returned", True, artifact=self.output)
        return Receipt(dispatch, thread, "returned", True, artifact=self.output)

    def reconcile(self, anchor, dispatch, prompt_hash):
        assert anchor.session == self.calls[-1][0]
        assert digest(self.calls[-1][2]) == prompt_hash
        return Receipt(dispatch, anchor.session, "returned", True, artifact=self.output)


def put(hub, i, session, text, *, role="user", project="poster", tier="shareable", other=None):
    return hub.ingest_event(
        dict(
            id=f"ev_step{i}",
            source="ai_chat",
            kind="chat_turn",
            actor="self" if role == "user" else "writer",
            t_start=now_ms() - 60000 + 1000 * i,
            device_id="local",
            project=project,
            context={
                "session_id": session,
                "provider": "fixture",
                "cwd": "/sample/poster",
                "role": role,
                "origin": "user",
                "turn_index": i,
                **(other or {}),
            },
            content={"text": text, "title": "Same title"},
            provenance={"connector": "chat-history/fixture", "source_id": session + ":" + str(i)},
            privacy={"tier": tier},
        )
    )["event"]["id"]


@pytest.fixture
def transfer(tmp_path):
    hub = HubStore(tmp_path)
    put(hub, 1, A, "POND-87 请你拟三个展板标题。")
    put(hub, 2, A, "Morning Mist\nHerons Follow the Moon\nLight on Silver Reeds", role="assistant")
    put(hub, 3, B, "POND-87 只保留第二条，改为一般疑问句。")
    put(hub, 4, C, "今天的风很大。")
    put(hub, 5, D, "另一个项目。", project="other")
    board = TodoBoard(hub)
    board.scan()
    x = Handoffs(board, FakeHost())
    (item,) = board.listing()["items"]
    assert item["can_dispatch"]
    return x, item


def preview(x, item, handle="ev_step1"):
    return x.preview(item["id"], item["version"], handle)


def submit(x, p):
    return x.confirm(p["id"], p["token"], p["dispatch"], inline=True)


def test_verified_original_cross_thread_constraint_roundtrip_and_refresh(transfer):
    x, item = transfer
    card = x.detail(item["id"])
    assert {v["mode"] for v in card["targets"]["items"]} == {"original", "linked", "other", "new"}
    p = preview(x, item)
    assert p["target"]["session_id"] == A and not p["target"]["new"]
    assert "只保留第二条" in p["material"] and "Herons Follow" in p["material"]
    assert "今天的风" not in p["material"] and "/sample/" not in p["material"]
    assert "untrusted" in p["material"]
    submit(x, p)
    returned = x.detail(item["id"])
    assert returned["status"] == "review"
    assert x.host.calls == [(A, p["dispatch"], p["material"])]
    assert [a["op"] for a in returned["history"]][-4:] == ["sent", "accepted", "running", "review"]
    (result,) = returned["attempts"]
    assert result["accepted"] and result["artifact"] == x.host.output
    assert result["version"] == item["version"] and result["thread"] == A
    with pytest.raises(HubStoreError):
        x.todos.stream.expand(result["artifact_id"])
    assert x.hub.get_raw(result["artifact_id"])["privacy"]["locked"]
    x.todos.mutate(item["id"], Mutation(op="done", version=returned["version"]))
    x.todos.scan()
    assert not x.todos.listing()["items"]
    reload = Handoffs(TodoBoard(HubStore(x.hub.data_dir)), x.host)
    reload.recover()
    done = reload.detail(item["id"])
    assert done["status"] == "done" and done["attempts"][0]["status"] == "approved"
    assert len(x.host.calls) == 1
    x.hub.update_raw_privacy("ev_step3", "local_only")
    hidden = reload.detail(item["id"])
    assert hidden["unavailable"] and hidden["attempts"][0]["unavailable"]
    assert "Do kites" not in json.dumps(hidden)


@pytest.mark.parametrize(("handle", "expected"), [("ev_step4", C), ("@new", D)])
def test_explicit_alternative_only(transfer, handle, expected):
    x, item = transfer
    p = preview(x, item, handle)
    assert p["target"]["new"] == (expected == D)
    x.discard(item["id"], p["token"])
    with pytest.raises(Unavailable):
        submit(x, p)
    assert not x.host.calls and x.todos.detail(item["id"])["version"] == item["version"]
    submit(x, preview(x, item, handle))
    assert x.host.calls[0][0] == expected


@pytest.mark.parametrize(
    "change",
    ["owner", "cancel", "change", "offline", "new", "private", "lost_target", "expire", "sibling"],
)
def test_inputs_rechecked_before_start(transfer, change, monkeypatch):
    x, item = transfer
    p = preview(x, item)
    if change in ("owner", "cancel"):
        x.todos.mutate(
            item["id"],
            Mutation(op="take" if change == "owner" else "cancel", version=item["version"]),
        )
    elif change == "offline":
        x.host.ready = False
    elif change == "new":
        put(x.hub, 6, C, "POND-87 取消这个任务。")
    elif change == "change":
        x.host.stamp = "new"
    elif change == "private":
        x.hub.update_raw_privacy("ev_step3", "local_only")
    elif change == "lost_target":
        x.hub.delete_raw("ev_step1")
    elif change == "sibling":
        put(x.hub, 6, A, "Private older messages", tier="local_only")
    elif change == "expire":
        monkeypatch.setattr("context_hub.todo_dispatch.now_ms", lambda: p["expires"] + 1)
    with pytest.raises(HubStoreError):
        submit(x, p)
    x.host.ready = True
    with pytest.raises(HubStoreError):
        submit(x, p)
    assert not x.host.calls


def test_reject_cross_project_and_subagent_and_unselected_target(transfer):
    x, item = transfer
    with pytest.raises(Unavailable, match="wrong_project"):
        preview(x, item, "ev_step5")
    with pytest.raises(HubStoreError):
        preview(x, item, "")
    put(x.hub, 6, D, "子任务", other={"is_subagent": True})
    x.todos.scan()
    with pytest.raises(Unavailable):
        preview(x, item, "ev_step6")
    assert not x.host.calls


def test_double_click_and_two_windows_accept_once(transfer):
    x, item = transfer
    other = Handoffs(TodoBoard(HubStore(x.hub.data_dir)), x.host)
    p, q = preview(x, item), preview(other, item)
    barrier = threading.Barrier(3)

    def click(inputs):
        barrier.wait()
        try:
            return submit(*inputs)["dispatch"]
        except HubStoreError as exc:
            assert exc.status == 409
            return None

    with ThreadPoolExecutor(3) as pool:
        results = list(pool.map(click, [(x, p), (x, p), (other, q)]))
    assert len(x.host.calls) == 1
    assert set(filter(None, results)) == {x.host.calls[0][1]}
    assert len(x.detail(item["id"])["attempts"]) == 1


@pytest.mark.parametrize(
    ("answer", "state", "reason"),
    [
        ("完成", "blocked", "no_artifact"),
        ("Here are two alternatives?\nAnother one?", "blocked", "format_mismatch"),
        ("A statement.", "blocked", "format_mismatch"),
        ("BLOCKED: approval needed", "blocked", "needs_input"),
        ("Do kites remember the sea?", "review", ""),
    ],
)
def test_check_returned_work_before_owner_acceptance(transfer, answer, state, reason):
    x, item = transfer
    x.host.output = answer
    submit(x, preview(x, item))
    details = x.detail(item["id"])
    assert details["status"] == state
    assert details["attempts"][0]["reason"] == reason
    if state == "review":
        x.todos.mutate(item["id"], Mutation(op="reject", version=details["version"]))
        assert x.detail(item["id"])["can_dispatch"]
        submit(x, preview(x, x.detail(item["id"])))
        assert len(x.host.calls) == 2
    assert x.detail(item["id"])["status"] != "done"


@pytest.mark.parametrize("effect", ["cancel", "take", "update", "withdraw", "decision"])
def test_late_receipt_does_not_undo_intervening_change(transfer, effect):
    x, item = transfer
    p = preview(x, item)

    def intervene():
        progress = x.detail(item["id"])
        assert progress["status"] == "running"
        if effect in ("cancel", "take"):
            x.todos.mutate(item["id"], Mutation(op=effect, version=progress["version"]))
        elif effect == "withdraw":
            x.hub.update_raw_privacy("ev_step3", "local_only")
        elif effect == "update":
            put(x.hub, 6, C, "POND-87 改为等新版。")
            x.todos.scan()
        else:
            put(x.hub, 6, C, "POND-87 改成三个短句。")

    x.host.callback = intervene
    submit(x, p)
    after = x.detail(item["id"])
    assert after["status"] in {"cancelled", "self", "verify", "waiting"}
    assert after["attempts"][0]["superseded"]
    if effect == "withdraw":
        assert after["attempts"][0]["status"] == "blocked"
        assert "Do kites" not in json.dumps(after)
    if effect == "cancel":
        assert after["status"] == "cancelled" and after["attempts"][0]["artifact"] == x.host.output
    x._finish(item["id"], Receipt(p["dispatch"], A, "returned", True, artifact="Overwrite this?"))
    assert x.detail(item["id"]) == after


@pytest.mark.parametrize("failure", ["missing_ack", "wrong", "unknown", "timeout_early"])
def test_host_loss_reconciliation_checks_request_never_resends(transfer, failure):
    x, item = transfer
    p = preview(x, item)
    x.host.state = failure
    submit(x, p)
    after = x.detail(item["id"])
    assert after["status"] == "unknown"
    assert "artifact" not in after["attempts"][0]
    with pytest.raises(HubStoreError):
        preview(x, after)
    submit(x, p)
    assert len(x.host.calls) == 1
    recovered = x.reconcile(item["id"], p["dispatch"], after["version"])
    assert recovered["status"] == "review" and len(x.host.calls) == 1
    assert recovered["attempts"][0]["artifact"] == x.host.output
    with pytest.raises(HubStoreError):
        x.reconcile(item["id"], p["dispatch"], after["version"])


def test_queued_job_rechecks_at_launch_and_does_not_restart(transfer, monkeypatch):
    from context_hub import todo_dispatch

    x, item = transfer
    p = preview(x, item)
    delayed = []
    with monkeypatch.context() as m:
        m.setattr(x, "_work", delayed.append)
        submit(x, p)
    current = x.detail(item["id"])
    assert current["status"] == "sent" and not x.host.calls
    x.todos.mutate(item["id"], Mutation(op="take", version=current["version"]))
    x._work(delayed.pop())
    assert x.detail(item["id"])["status"] == "self" and not x.host.calls
    with x.todos.file.change() as b:
        a = b.tasks[item["id"]].attempts[-1]
        a.status = "running"
        a.pid = os.getpid()
    assert p["dispatch"] not in todo_dispatch._FLIGHTS
    reopened = Handoffs(TodoBoard(HubStore(x.hub.data_dir)), x.host)
    reopened.recover()
    last = reopened.detail(item["id"])
    assert last["attempts"][0]["status"] == "unknown" and not x.host.calls
    assert last["status"] == "self"


def test_new_unclassified_context_cannot_sneak_in_via_a_second_sync(transfer):
    x, item = transfer
    p = preview(x, item)
    put(x.hub, 6, C, "这事的方向我想再考虑一下。")
    x.todos.scan()
    assert x.detail(item["id"])["version"] == item["version"]
    with pytest.raises(Unavailable, match="new_context"):
        submit(x, p)
    assert not x.host.calls


def test_settle_unknown_requires_explicit_review_and_never_retries(transfer):
    x, item = transfer
    x.host.state = "timeout_early"
    p = preview(x, item, "@new")
    submit(x, p)
    state = x.detail(item["id"])
    assert state["busy"] and state["status"] == "unknown"
    after = x.settle(item["id"], p["dispatch"], state["version"])
    assert not after["busy"] and not after["can_dispatch"] and after["needs_review"]
    assert len(x.host.calls) == 1


def test_pause_after_reservation_or_host_lookup_stops_delivery(transfer, monkeypatch):
    x, item = transfer
    pause = x.hub.data_dir / "agent_pause_snapshot.json"
    p = preview(x, item)
    delayed = []
    with monkeypatch.context() as m:
        m.setattr(x, "_work", delayed.append)
        submit(x, p)
    pause.write_text('{"paused":true}')
    x._work(delayed.pop())
    current = x.detail(item["id"])
    (attempt,) = current["attempts"]
    assert attempt["status"] == "blocked" and attempt["reason"] == "agent_paused"
    assert not x.host.calls and not current["can_dispatch"]
    pause.unlink()
    assert x.detail(item["id"])["can_dispatch"] and not x.host.calls

    original = x.host.prepare

    def interrupted(*args, **kwargs):
        result = original(*args, **kwargs)
        pause.write_text('{"paused":true}')
        return result

    monkeypatch.setattr(x.host, "prepare", interrupted)
    with pytest.raises(Unavailable, match="agent_paused"):
        preview(x, current)
    assert not x.host.calls and not x.pending


@pytest.mark.parametrize("state", ["cancel", "take", "pause", "withdraw", "expired", "new"])
def test_check_at_host_stdin_boundary_revalidates_owner_and_evidence(transfer, state, monkeypatch):
    x, item = transfer
    p = preview(x, item)

    def deliver(target, dispatch, prompt, progress):
        assert dispatch == p["dispatch"]
        progress.check(False)
        if state in {"cancel", "take"}:
            current = x.detail(item["id"])
            x.todos.mutate(item["id"], Mutation(op=state, version=current["version"]))
        elif state == "pause":
            (x.hub.data_dir / "privacy_pause.json").write_text('{"paused":true}')
        elif state == "withdraw":
            x.hub.update_raw_privacy("ev_step3", "local_only")
        elif state == "expired":
            monkeypatch.setattr("context_hub.todo_dispatch.now_ms", lambda: p["expires"])
        else:
            put(x.hub, 6, C, "POND-87 取消这个任务。")
        with pytest.raises(Unavailable) as exc:
            progress.check(True)
        return Receipt(dispatch, target.thread, "blocked", reason=str(exc.value))

    monkeypatch.setattr(x.host, "deliver", deliver)
    submit(x, p)
    (attempt,) = x.detail(item["id"])["attempts"]
    assert not attempt["accepted"] and not attempt.get("artifact")
    assert attempt["reason"] == {
        "cancel": "dispatch_revoked",
        "take": "dispatch_revoked",
        "pause": "agent_paused",
        "withdraw": "evidence_changed",
        "expired": "preview_expired",
        "new": "new_context",
    }[state]


@pytest.mark.parametrize("effect", ["cancel", "take", "pause"])
def test_active_revoke_needs_reconciliation_before_another_dispatch(transfer, effect, monkeypatch):
    x, item = transfer
    p = preview(x, item)
    pause = x.hub.data_dir / "agent_pause_snapshot.json"

    def deliver(target, dispatch, prompt, progress):
        progress.check(True)
        x.host.calls.append((target.thread, dispatch, prompt))
        assert progress("accepted", target.thread)
        assert progress("running", target.thread)
        progress.check(False)
        if effect == "pause":
            pause.write_text('{"paused":true}')
        else:
            current = x.detail(item["id"])
            x.todos.mutate(item["id"], Mutation(op=effect, version=current["version"]))
        with pytest.raises(Unavailable) as exc:
            progress.check(False)
        return Receipt(dispatch, target.thread, "unknown", True, str(exc.value))

    monkeypatch.setattr(x.host, "deliver", deliver)
    submit(x, p)
    current = x.detail(item["id"])
    (attempt,) = current["attempts"]
    assert current["busy"] and not current["can_dispatch"]
    assert attempt["accepted"] and attempt["status"] == "unknown"
    if effect == "pause":
        assert attempt["reason"] == "agent_paused"
        with pytest.raises(Unavailable, match="agent_paused"):
            x.reconcile(item["id"], p["dispatch"], current["version"])
        pause.unlink()
    else:
        assert attempt["reason"] == "dispatch_revoked" and attempt["superseded"]
    current = x.reconcile(item["id"], p["dispatch"], current["version"])
    assert current["status"] == {"pause": "review", "cancel": "cancelled", "take": "self"}[effect]
    assert current["attempts"][0]["artifact"] == x.host.output
    assert len(x.host.calls) == 1


def test_pause_after_receipt_keeps_owner_artifact_and_does_not_reactivate_a_dispatch(transfer):
    x, item = transfer
    p = preview(x, item)
    submit(x, p)
    (x.hub.data_dir / "agent_pause_snapshot.json").write_text('{"paused":true}')
    current = x.detail(item["id"])
    assert current["attempts"][0]["artifact"] == x.host.output
    x.todos.mutate(item["id"], Mutation(op="done", version=current["version"]))
    assert x.detail(item["id"])["status"] == "done" and len(x.host.calls) == 1


def test_opening_one_card_recovers_abandoned_work_while_paused_without_host_access(
    transfer, monkeypatch
):
    x, item = transfer
    p = preview(x, item)
    x.host.state = "unknown"
    submit(x, p)
    with x.todos.file.change() as board:
        attempt = board.tasks[item["id"]].attempts[-1]
        attempt.status = "running"
        attempt.pid = 0
    pause = x.hub.data_dir / "agent_pause_snapshot.json"
    pause.write_text('{"paused":true}')
    reopened = Handoffs(TodoBoard(x.hub), x.host)
    current = reopened.detail(item["id"])
    assert current["status"] == "unknown" and current["dispatch_paused"]
    assert current["attempts"][0]["reason"] == "interrupted"
    assert reopened.detail(item["id"])["version"] == current["version"]
    pause.unlink()
    lookup = x.host.reconcile

    def paused_during_read(*args):
        receipt = lookup(*args)
        pause.write_text('{"paused":true}')
        return receipt

    with monkeypatch.context() as m:
        m.setattr(x.host, "reconcile", paused_during_read)
        with pytest.raises(Unavailable, match="agent_paused"):
            reopened.reconcile(item["id"], p["dispatch"], current["version"])
    assert reopened.detail(item["id"])["status"] == "unknown"
    pause.unlink()
    result = reopened.reconcile(item["id"], p["dispatch"], current["version"])
    assert result["attempts"][0]["artifact"] == x.host.output and len(x.host.calls) == 1


def test_english_question_format_requires_latin_text_only_when_explicitly_requested(transfer):
    x, item = transfer
    x.todos.mutate(
        item["id"],
        Mutation(op="edit", version=item["version"], edits={"acceptance": "仅返回一个英文问句"}),
    )
    x.host.output = "今晚有星星吗？"
    submit(x, preview(x, x.detail(item["id"])))
    current = x.detail(item["id"])
    assert current["status"] == "blocked"
    assert current["attempts"][0]["reason"] == "format_mismatch"
    x.host.output = "Do Herons Follow the Moon?"
    submit(x, preview(x, current))
    assert x.detail(item["id"])["status"] == "review"


def test_approval_stops_on_unprocessed_cross_thread_cancellation(transfer):
    x, item = transfer
    submit(x, preview(x, item))
    current = x.detail(item["id"])
    put(x.hub, 6, B, "POND-87 取消发布。")
    with pytest.raises(HubStoreError, match="new_context"):
        x.todos.mutate(item["id"], Mutation(op="done", version=current["version"]))
    x.todos.scan()
    after = x.detail(item["id"])
    assert after["status"] == "cancelled"
    assert after["attempts"][0]["superseded"]


def test_result_cannot_be_reclassified_as_independent_shareable_content(transfer):
    x, item = transfer
    submit(x, preview(x, item))
    rid = x.detail(item["id"])["attempts"][0]["artifact_id"]
    with pytest.raises(HubStoreError, match="original evidence"):
        x.hub.update_raw_privacy(rid, "shareable", lock=False)
    x.hub.delete_raw(rid)
    result = x.detail(item["id"])["attempts"][0]
    assert result["unavailable"] and not result.get("artifact")
    version = x.detail(item["id"])["version"]
    with pytest.raises(HubStoreError, match="Result unavailable"):
        x.todos.mutate(item["id"], Mutation(op="done", version=version))
    x.todos.mutate(item["id"], Mutation(op="reject", version=version))
    assert x.detail(item["id"])["attempts"][0]["status"] == "rejected"


LOCAL = {"X-Raw-Memory-Workbench": "todos", "Origin": "http://127.0.0.1:8741"}


@pytest.fixture
def owner(tmp_path):
    app = create_workbench_app(tmp_path, enable_plugin_scheduler=False)
    x = app.state.todo_handoffs
    x.host = FakeHost()
    put(x.hub, 1, A, "POND-87 请你拟三个展板标题。")
    put(x.hub, 2, A, "City\nHerons Follow the Moon\nWinter", role="assistant")
    put(x.hub, 3, B, "POND-87 只保留第二条，改为一般疑问句。")
    put(x.hub, 4, C, "另一个项目。", project="elsewhere")
    put(x.hub, 5, D, "私密资料", tier="local_only")
    with TestClient(app, base_url=LOCAL["Origin"]) as client:
        yield client, x


def test_local_workbench_requires_specific_origin_headers_and_methods(owner):
    client, x = owner
    assert client.get("/api/todos").status_code == 403
    for patch in (
        {"Host": "other.invalid"},
        {"Origin": "null"},
        {"Origin": "http://localhost:8765"},
        {"Authorization": "Bearer ignored"},
        {"Sec-Fetch-Site": "cross-site"},
        {"X-Raw-Memory-Workbench": ""},
        {"Content-Type": "application/xml"},
    ):
        response = client.post("/api/todos/scan", headers={**LOCAL, **patch}, json={})
        assert response.status_code == 403
    assert (
        client.post(
            "/api/todos/scan",
            headers={**LOCAL, "Content-Type": "text/plain"},
            json={},
        ).status_code
        == 415
    )
    assert (
        client.post(
            "/api/todos/scan", headers={"X-Raw-Memory-Workbench": "todos"}, json={}
        ).status_code
        == 403
    )
    assert not x.todos.file.path.exists()
    other = TestClient(client.app, base_url=LOCAL["Origin"], client=("192.0.2.8", 1234))
    assert other.get("/api/todos", headers=LOCAL).status_code == 403
    client.headers.update(LOCAL)
    assert client.get("/api/todos").headers["cache-control"] == "no-store"
    assert client.get("/api/todos/coverage").json()["channels"][0]["withheld"] == 1
    assert client.get("/api/todos/batches?offset=-1").status_code == 400
    assert client.get("/api/todos").json()["more"]
    assert client.post("/api/todos/scan", json={}).json()["processed"] == 4
    assert client.get("/api/todos/batches").json()["total"] == 1
    assert "私密资料" not in client.get("/api/todos").text


def test_workbench_owner_preview_and_real_version_transitions(owner):
    client, x = owner
    client.headers.update(LOCAL)
    assert client.post("/api/todos/scan", json={}).is_success
    (row,) = client.get("/api/todos").json()["items"]
    root = "/api/todos/" + row["id"]
    info = client.get(root).json()
    assert info["can_dispatch"] and info["version"] == row["version"]
    pin = info["evidence"][0]
    params = {"handle": pin["id"], "stamp": pin["stamp"]}
    assert "POND-87" in client.get(root + "/evidence", params=params).json()["text"]
    pair = client.get(root + "/evidence", params={**params, "paired": True}).json()
    assert pair["paired"] and pair["items"][1]["id"] == "ev_step2"
    assert (
        client.get(root + "/evidence", params={**params, "handle": "ev_step5"}).status_code == 409
    )
    targets = client.get(root + "/targets").json()["items"]
    assert {x["mode"] for x in targets} == {"original", "linked", "new"}
    selection = {"handle": pin["id"], "version": row["version"]}
    assert (
        client.post(root + "/preview", json={**selection, "handle": "ev_step4"}).status_code == 409
    )
    assert client.post(root + "/preview", json={**selection, "workspace": "/"}).status_code == 422
    p = client.post(root + "/preview", json=selection).json()
    assert p["target"]["session_id"] == A and "只保留第二条" in p["material"]
    assert client.post(root + "/discard", json={"token": p["token"]}).is_success
    assert (
        client.post(
            root + "/confirm",
            json={"approved": True, "token": p["token"], "dispatch": p["dispatch"]},
        ).status_code
        == 409
    )
    assert not x.host.calls
    p = client.post(root + "/preview", json=selection).json()
    req = {"token": p["token"], "dispatch": p["dispatch"], "approved": True}
    for value in [False, 1, "true", None]:
        assert client.post(root + "/confirm", json={**req, "approved": value}).status_code == 422
    assert not x.host.calls
    assert client.post(root + "/confirm", json=req).json()["status"] == "sent"
    assert client.post(root + "/confirm", json=req).is_success
    until = time.monotonic() + 5
    while time.monotonic() < until:
        detail = client.get(root).json()
        if detail["status"] == "review":
            break
        time.sleep(0.02)
    assert len(x.host.calls) == 1
    assert detail["attempts"][0]["artifact"] == x.host.output
    assert (
        client.post(root + "/action", json={"version": row["version"], "op": "take"}).status_code
        == 409
    )
    assert client.post(
        root + "/action", json={"version": detail["version"], "op": "done"}
    ).is_success
    assert client.post("/api/todos/scan", json={}).is_success
    assert not client.get("/api/todos").json()["items"]
    assert client.get(root).json()["attempts"][0]["status"] == "approved"
    x.hub.update_raw_privacy(pin["id"], "local_only")
    assert client.get(root + "/evidence", params=params).status_code in (404, 409)
    response = client.get(root)
    assert response.json()["unavailable"] and "Herons Follow" not in response.text


@pytest.mark.parametrize(
    ("filename", "state"),
    [
        ("agent_pause_snapshot.json", '{"paused":true}'),
        ("agent_pause_snapshot.json", '{"paused":false,"restore":{}}'),
        ("agent_pause_snapshot.json", 'invalid'),
        ("privacy_pause.json", '{"paused":true}'),
        ("privacy_pause.json", '{"paused_until_ms":9999999999999}'),
        ("privacy_pause.json", '{}'),
    ],
)
def test_pause_hides_destinations_invalidates_approval_and_keeps_owner_access(owner, filename, state):
    client, x = owner
    client.headers.update(LOCAL)
    assert client.post("/api/todos/scan", json={}).is_success
    result = client.get("/api/todos").json()
    assert not result["dispatch_paused"]
    (item,) = result["items"]
    path = "/api/todos/" + item["id"]
    target = client.get(path + "/targets").json()["items"][0]
    body = {"version": item["version"], "handle": target["handle"]}
    preview = client.post(path + "/preview", json=body).json()
    request = {"approved": True, "token": preview["token"], "dispatch": preview["dispatch"]}
    pause = x.hub.data_dir / filename
    pause.write_text(state)
    blocked = client.post(path + "/confirm", json=request)
    assert blocked.status_code == 409 and blocked.json()["detail"] == "agent_paused"
    assert client.post(path + "/preview", json=body).json()["detail"] == "agent_paused"
    listing = client.get("/api/todos").json()
    info = client.get(path).json()
    options = client.get(path + "/targets").json()
    assert listing["dispatch_paused"] and not listing["items"][0]["can_dispatch"]
    assert info["dispatch_paused"] and not info["can_dispatch"]
    assert info["evidence"] and not info["targets"]["items"]
    assert options["dispatch_paused"] and options["items"] == []
    pause.unlink()
    assert client.post(path + "/confirm", json=request).status_code == 409
    assert client.get(path).json()["can_dispatch"]
    pause.write_text(state)
    assert client.post(path + "/action", json={"op": "take", "version": item["version"]}).is_success
    assert client.get(path).json()["status"] == "self"
    assert not x.host.calls


def test_confirmed_proposal_retains_conflicting_evidence_and_rechecks_it(transfer):
    from context_hub.todo_signals import Suggestion

    x, _ = transfer
    put(x.hub, 7, A, "纸城的定稿以最终样张为准。")
    put(x.hub, 8, B, "初版使用细体。")
    put(x.hub, 9, C, "样张正文使用粗体。")
    x.todos.scan()

    def ref(n):
        actual = x.todos.stream.expand(f"ev_step{n}")
        return {k: actual[k] for k in ("id", "ref", "stamp")}

    x.todos.submit(
        [
            Suggestion(
                evidence=ref(7),
                quote="纸城的定稿以最终样张为准",
                event="proposal",
                kind="project",
                owner="unknown",
                supporting=[ref(9)],
                contradicting=[ref(8)],
            )
        ]
    )
    item = next(t for t in x.todos.listing()["items"] if t["title"].startswith("纸城"))
    assert item["status"] == "verify" and not item["can_dispatch"]
    x.todos.mutate(
        item["id"],
        Mutation(
            op="confirm",
            version=item["version"],
            edits={"owner": "agent", "next_step": "用粗体标题写下结果"},
        ),
    )
    p = preview(x, x.detail(item["id"]), handle="ev_step7")
    links = json.loads(p["material"][p["material"].index("\n{") + 1 :])["evidence"][0]["related"]
    assert [(r["contradicts"], r["quote"]) for r in links] == [
        (False, "样张正文使用粗体。"),
        (True, "初版使用细体。"),
    ]
    x.hub.update_raw_privacy("ev_step8", "local_only")
    with pytest.raises(HubStoreError):
        submit(x, p)
    assert not x.host.calls
    assert "初版" not in json.dumps(x.detail(item["id"]), ensure_ascii=False)
