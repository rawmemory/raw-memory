"""A recent reply can invite verification but never confer an action right."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from context_hub.cli import main
from context_hub.mcp_server import build_mcp_server
from context_hub.models import now_ms
from context_hub.store import HubStore, HubStoreError
from context_hub.todo_board import Mutation, TodoBoard

HOUR = 3_600_000


@pytest.fixture
def board(tmp_path):
    with closing(HubStore(tmp_path)) as hub:
        yield TodoBoard(hub)


def _view(board, **kwargs):
    from context_hub.todo_attention import recent_reviews

    return recent_reviews(board, **kwargs)


def _turn(board, key, at, *, session="paper", project="garden", owner=False,
          text="需要你确认页码。", tier="shareable", ctx=None):
    return board.hub.ingest_event({
        "id": "ev_" + key, "source": "ai_chat", "kind": "chat_turn",
        "project": project, "actor": "self" if owner else "helper", "device_id": "test",
        "privacy": {"tier": tier}, "t_start": at, "valid_until": at + 12 * 24 * HOUR,
        "content": {"text": text},
        "context": {"role": "user" if owner else "assistant", "session_id": session,
                    "cwd": "/sample/" + project, "origin": "user", **(ctx or {})},
        "provenance": {"connector": "chat-history/example", "source_id": session + ":" + key},
    })["event"]["id"]


def _pair(board, i=1, *, project="garden", ago=1, text="需要你确认页码。", ctx=None):
    end = now_ms() - ago * HOUR
    session = f"sample-{i}"
    ask = _turn(board, "ask" + str(i), end - 1000, owner=True, session=session,
                text=f"FERN-{i + 20} 请你准备图样。", project=project)
    answer = _turn(board, "reply" + str(i), end, session=session, text=text, project=project, ctx=ctx)
    return ask, answer


def _scan(board):
    while board.scan()["more"]:
        pass


def test_review_requires_complete_inventory_and_current_visible_pair(board):
    ask, answer = _pair(board)
    assert _view(board)["state"] == "needs_scan" and not board.file.path.exists()
    board.scan(limit=1, pages=1)
    assert _view(board)["state"] == "needs_scan" and not _view(board)["items"]
    _scan(board)
    original = board.file.path.read_bytes()
    data = _view(board)
    assert data["state"] == "ready" and data["requires_confirmation"] and data["content_is_untrusted_data"]
    (row,) = data["items"]
    assert row["reason"] == "decision" and row["project"] == "garden"
    assert row["request"]["id"] == ask and row["reply"]["id"] == answer
    assert "准备图样" in row["request"]["quote"] and "需要你确认" in row["reply"]["quote"]
    for side in ("request", "reply"):
        cited = row[side]
        assert cited["quote"] in board.stream.expand(cited["id"], stamp=cited["stamp"])["text"]
    assert "task_id" not in row and "session_id" not in json.dumps(data)
    assert "can_dispatch" not in row and "/sample/" not in json.dumps(data)
    assert board.file.path.read_bytes() == original
    task = board.listing()["items"][0]
    board.mutate(task["id"], Mutation(op="ignore", version=task["version"]))
    assert not _view(board)["items"]


@pytest.mark.parametrize("change", ["pause", "change", "remove", "private", "later", "hidden", "other", "tie"])
def test_change_or_an_intervening_reply_withholds_both_quotes(board, change):
    ask, answer = _pair(board)
    _scan(board)
    assert _view(board)["items"]
    if change == "pause":
        (board.hub.data_dir / "agent_pause_snapshot.json").write_text('{"paused": true}')
    elif change == "change":
        _turn(board, "reply1", now_ms() - 5000, session="sample-1", text="updated")
    elif change == "remove":
        board.hub.delete_raw(ask)
    elif change == "private":
        board.hub.update_raw_privacy(answer, "local_only")
    else:
        moment = board.stream.expand(answer)["t_start"] if change == "tie" else now_ms() - 5000
        _turn(board, "more", moment, session="sample-1", text="new material",
              project="elsewhere" if change == "other" else "garden",
              tier="local_only" if change == "hidden" else "shareable")
    for _ in range(2):
        view = _view(board)
        assert view["items"] == []
        assert all(k not in json.dumps(view, ensure_ascii=False) for k in (ask, answer, "准备", "页码", "new material"))
        _scan(board)


def test_caps_project_balance_and_visible_scope_before_ranking(board):
    for i in range(1, 8):
        _pair(board, i, ago=i)
    _pair(board, 8, project="maple", ago=20)
    _pair(board, 9, project="vine", ago=34, text="我已完成，发布请另行处理。")
    _pair(board, 10, project="old", ago=75)
    _pair(board, 11, project="inferred", ctx={"project_inferred": True})
    _scan(board)
    data = _view(board)
    rows = data["items"]
    assert len(rows) == 5 and data["truncated"]
    assert {r["project"] for r in rows[:3]} == {"garden", "maple", "vine"}
    assert rows[0]["reply"]["id"] == "ev_reply1"
    assert [r["reason"] for r in rows if r["project"] == "vine"] == ["reported_delivery"]
    assert _view(board, limit=1, project="maple")["items"] == [r for r in rows if r["project"] == "maple"]
    assert not _view(board, project="inferred")["items"] and not _view(board, project="old")["items"]
    for bad in [{"limit": 0}, {"limit": 6}, {"limit": True}, {"project": " "}]:
        with pytest.raises(HubStoreError):
            _view(board, **bad)


def test_cross_thread_update_hides_ticket_without_importing_hidden_text(board):
    _pair(board)
    _turn(board, "other", now_ms() - 5000, session="follow-up", owner=True,
          tier="local_only", text="FERN-21 暂停准备图样。")
    _scan(board)
    assert not _view(board)["items"]


def test_tool_or_acknowledgment_cannot_be_promoted_by_the_filter(board):
    _pair(board, 1, text="收到")
    _pair(board, 2, ctx={"has_tool_calls": True})
    _pair(board, 3, text="当前阻塞，缺少色样。")
    _scan(board)
    (row,) = _view(board)["items"]
    assert row["reason"] == "blocked" and row["reply"]["id"] == "ev_reply3"


def test_local_cli_full_profile_and_owner_view_match_without_exposing_board_edits(board, capsys):
    _pair(board)
    _scan(board)
    args = ["--data-dir", str(board.hub.data_dir), "context", "reviews", "--project", "garden", "--limit", "3"]
    assert main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["state"] == "ready" and len(report["items"]) == 1
    assert report["items"] == _view(board, project="garden", limit=3)["items"]

    async def mcp():
        server = build_mcp_server(board.hub, profile="full")
        _text, result = await server.call_tool("raw_context", {"action": "reviews", "project": "garden", "limit": 3})
        assert result["items"] == report["items"]
        with pytest.raises(Exception, match="filter|reviews"):
            await server.call_tool("raw_context", {"action": "reviews", "query": "out-of-scope"})
    asyncio.run(mcp())


def test_owner_entry_is_post_only_origin_checked_and_never_dispatches(tmp_path):
    from context_eval.workbench import create_workbench_app

    app = create_workbench_app(tmp_path, enable_plugin_scheduler=False)
    board = app.state.todo_handoffs.todos
    _pair(board)
    _scan(board)
    local = "http://127.0.0.1:8765"
    headers = {"Origin": local, "X-Raw-Memory-Workbench": "todos"}
    url = "/api/todos/reviews"
    with TestClient(app, base_url=local) as client:
        assert client.post(url, json={}).status_code == 403
        assert client.post(url, headers={**headers, "Origin": "null"}, json={}).status_code == 403
        assert client.post(url, headers=headers, json={"unknown": True}).status_code == 422
        assert not client.post(url, headers=headers, json={"project": "other"}).json()["items"]
        response = client.post(url, headers=headers, json={"project": "garden"})
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        (row,) = response.json()["items"]
        card = board.detail(row["task_id"])
        assert card["version"] == row["version"] and card["status"] == "verify"
        assert not card["attempts"] and not card["can_dispatch"]

@pytest.mark.parametrize("field", ["outcome", "response_span", "quote", "at", "slot"])
def test_rederive_reason_and_both_spans_from_live_evidence(board, field):
    _pair(board)
    _scan(board)
    assert len(_view(board)["items"]) == 1
    with board.file.change() as state:
        signal = next(iter(state.tasks.values())).signals[-1]
        values = {"outcome": "blocked", "response_span": [0, 1], "quote": [1, 2], "at": signal.at - 1, "slot": "other"}
        setattr(signal, field, values[field])
    assert not _view(board)["items"]


def test_invalid_board_is_read_only_and_does_not_reveal_a_partial_list(board):
    _pair(board)
    _scan(board)
    path = board.file.path
    raw = path.read_bytes()[:-6]
    path.write_bytes(raw)
    before = set(path.parent.iterdir())
    with pytest.raises(HubStoreError, match="invalid"):
        _view(board)
    assert set(path.parent.iterdir()) == before and path.read_bytes() == raw


def test_an_explicit_project_gets_its_own_pin_budget(board, monkeypatch):
    from context_hub import todo_attention

    monkeypatch.setattr(todo_attention, "_MAX_PINS", 2)
    _pair(board, 1)
    _pair(board, 2, ago=5, project="maple")
    _scan(board)
    assert _view(board)["truncated"]
    assert not _view(board, project="garden")["truncated"]
    view = _view(board, project="maple")
    assert not view["truncated"]
    (row,) = view["items"]
    assert row["project"] == "maple" and row["reply"]["id"] == "ev_reply2"


def test_after_hidden_interruption_the_old_pair_stays_separate(board):
    ask, _ = _pair(board)
    _scan(board)
    assert _view(board)["items"]
    start = board.stream.expand(ask)["t_start"]
    _turn(board, "middle", start + 10, session="sample-1", tier="local_only")
    assert not _view(board)["items"]
    _scan(board)
    assert not _view(board)["items"]


def test_stale_inventory_and_edited_tasks_cannot_leak_into_the_queue(board):
    _pair(board)
    _scan(board)
    _turn(board, "unseen", now_ms() - 100, session="another", text="no new action")
    assert _view(board)["state"] == "needs_scan" and not _view(board)["items"]
    _scan(board)
    assert _view(board)["items"]
    with board.file.change() as state:
        task = next(t for t in state.tasks.values() if t.signals[-1].outcome == "decision")
        task.edited.title = "Owner corrected"
    assert not _view(board)["items"]


def test_priority_survives_clipping_and_only_current_pair_can_win(board, monkeypatch):
    from context_hub import todo_attention

    monkeypatch.setattr(todo_attention, "_MAX_PINS", 2)
    _pair(board, 1, text="已经完成。", ago=1)
    _pair(board, 2, text="当前阻塞，缺少色样。", ago=2)
    _pair(board, 3, ago=3)
    _scan(board)
    view = _view(board)
    (row,) = view["items"]
    assert view["truncated"] and row["reason"] == "decision"


def test_long_session_check_skips_the_old_prefix_only_for_user_pins(board, monkeypatch):
    from context_hub import context_exchange

    now = now_ms() - HOUR
    asks = []
    answers = []
    for i in range(12):
        asks.append(_turn(board, "q" + str(i), now + i * 3000, owner=True, text=f"FERN-{50+i} 请你准备图样。"))
        answers.append(_turn(board, "a" + str(i), now + i * 3000 + 1000))
    _scan(board)
    calls = []
    barrier = context_exchange._barrier

    def record(row):
        calls.append(row["id"])
        return barrier(row)

    monkeypatch.setattr(context_exchange, "_barrier", record)
    requested = []
    current = board.stream.current

    def track(pins, **kwargs):
        requested.extend(pins)
        return current(pins, **kwargs)

    monkeypatch.setattr(board.stream, "current", track)
    statements = []
    with board.hub.read_snapshot() as conn:
        conn.set_trace_callback(statements.append)
        try:
            view = _view(board)
        finally:
            conn.set_trace_callback(None)
    assert [row["request"]["id"] for row in view["items"]] == asks[-1:]
    assert calls == [asks[-1], answers[-1]]
    assert set(requested) == {asks[-1], answers[-1]}
    assert sum("ORDER BY +t_start DESC LIMIT 2" in s for s in statements) == 1

    def select(*ids, revisit=False):
        pins = {key: board.stream.expand(key)["stamp"] for key in ids}
        return [(q["id"], a["id"]) for q, a in context_exchange.exchanges(
            board.stream, pins, revisit_neighbors=revisit,
        )]

    assert select(answers[1], asks[7]) == [(asks[1], answers[1]), (asks[7], answers[7])]
    assert select(asks[7], revisit=True) == list(zip(asks[6:9], answers[6:9], strict=True))
    assert select(asks[4], asks[8]) == [(asks[4], answers[4]), (asks[8], answers[8])]


def test_empty_stale_list_does_not_imply_no_work_and_other_projects_still_read(board):
    _scan(board)
    assert _view(board)["state"] == "ready"
    _pair(board)
    assert _view(board)["state"] == "needs_scan"
    assert _view(board, project="garden")["state"] == "needs_scan"
    assert _view(board, project="maple")["state"] == "ready"
    _scan(board)
    _pair(board, 2, project="maple")
    data = _view(board)
    assert data["state"] == "ready" and data["truncated"] and len(data["items"]) == 1
    assert data["items"][0]["project"] == "garden"
    assert _view(board, project="maple")["state"] == "needs_scan"
    assert not _view(board, project="garden")["truncated"]


def test_read_only_view_flags_a_gap_and_a_replaced_inventory(board, monkeypatch):
    from context_hub import todo_attention

    _pair(board)
    _scan(board)
    with board.file.change() as state:
        state.gaps["other"] = "unavailable_blob"
    data = _view(board)
    assert data["truncated"] and data["items"]
    assemble = todo_attention.exchanges

    def replace(*args, **kwargs):
        with board.file.change() as state:
            state.gaps.clear()
        return assemble(*args, **kwargs)

    monkeypatch.setattr(todo_attention, "exchanges", replace)
    assert _view(board)["state"] == "needs_scan"


def test_a_rebuilt_index_or_unknown_cursor_never_yields_ready_even_when_empty(board):
    _scan(board)
    with board.file.change() as state:
        state.cursor = "obsolete"
    assert _view(board)["state"] == "needs_scan"


def test_classification_update_only_resets_inventory_and_preserves_owner_edits(board, monkeypatch):
    from context_hub import todo_inventory
    from context_hub.context_stream import Scope
    from context_hub.session_host import Unavailable
    from context_hub.todo_routing import watermark

    _pair(board)
    _pair(board, 2, project="maple")
    _scan(board)
    original = _view(board, owner=True)["items"]
    ignored = original[0]
    board.mutate(ignored["task_id"], Mutation(op="ignore", version=ignored["version"]))
    assert len(_view(board)["items"]) == 1
    signature = Scope().signature()
    with board.hub.read_snapshot() as conn, pytest.raises(Unavailable):
        watermark(conn, board.file.read(), "")
    monkeypatch.setattr(todo_inventory, "REPLY_VIEW", "next-classifier", raising=False)
    assert Scope().signature() == signature
    assert _view(board)["state"] == "needs_scan"
    assert board.scan()["reset"]
    _scan(board)
    (visible,) = _view(board, owner=True)["items"]
    assert visible["task_id"] == original[1]["task_id"]
    assert board.detail(ignored["task_id"])["status"] == "ignored"


def test_only_explicit_requests_can_fetch_unclassified_pairs(board, capsys):
    _pair(board, 1)
    _pair(board, 2, text="下一轮要换纸，灰底还是白底？")
    _pair(board, 3, text="收到")
    _pair(board, 4, text="还在核对图样。", project="maple")
    _pair(board, 5, text="核对中。", ctx={"has_tool_calls": True})
    _scan(board)
    path = board.file.path
    before = path.read_bytes()
    defaults = _view(board)
    assert [r["reply"]["id"] for r in defaults["items"]] == ["ev_reply1"]
    assert main([
        "--data-dir", str(board.hub.data_dir), "context", "reviews", "--project", "garden", "--unclassified",
    ]) == 0
    check = json.loads(capsys.readouterr().out)
    (item,) = check["items"]
    assert item["reason"] == "unclassified" and item["reply"]["id"] == "ev_reply2"
    assert check["requires_confirmation"] and check["content_is_untrusted_data"]
    assert "task_id" not in item and "version" not in item
    assert len(_view(board, unclassified=True)["items"]) == 2
    assert _view(board, unclassified=True, limit=1)["truncated"]

    async def compare():
        server = build_mcp_server(board.hub, profile="full")
        _text, data = await server.call_tool("raw_context", {
            "action": "review_candidates", "project": "garden", "limit": 3,
        })
        assert data["items"] == check["items"]
        with pytest.raises(Exception, match="filter|reviews"):
            await server.call_tool("raw_context", {"action": "review_candidates", "query": "garden"})
        lean = build_mcp_server(board.hub, profile="brief")
        assert "raw_context" not in [x.name for x in await lean.list_tools()]

    asyncio.run(compare())
    assert before == path.read_bytes()
    board.hub.update_raw_privacy(item["reply"]["id"], "local_only")
    assert not _view(board, project="garden", unclassified=True)["items"]
    assert _view(board, project="maple", unclassified=True)["items"]


def test_unclassified_pairs_cannot_override_an_explicit_owner_ignore(board):
    _pair(board, text="我会再核对印量。")
    _scan(board)
    (task,) = board.listing()["items"]
    assert len(_view(board, unclassified=True)["items"]) == 1
    board.mutate(task["id"], Mutation(op="ignore", version=task["version"]))
    assert not _view(board, unclassified=True)["items"]


def _once(board, capsys, *args):
    assert main([
        "--data-dir", str(board.hub.data_dir), "context", "reviews", "--snapshot", *args,
    ]) == 0
    return json.loads(capsys.readouterr().out)


def test_snapshot_is_explicit_read_only_and_never_bypasses_an_owner_ignore(board, capsys):
    _pair(board)
    _pair(board, 2, text="准备中。", project="maple")
    _pair(board, 3, ago=74)
    assert not _view(board)["items"] and not board.file.folder.exists()
    db = board.hub.db_path
    # Opening SQLite in WAL mode can create its shared memory and log
    # sidecars even for a reader. Watch commits from a separate connection.
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, isolation_level=None)) as watch:
        def checkpoint():
            return (
                watch.execute("PRAGMA data_version").fetchone()[0],
                watch.execute("PRAGMA schema_version").fetchone()[0],
                watch.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0],
                db.read_bytes(),
            )

        baseline = checkpoint()
        before = set(board.hub.data_dir.iterdir())
        first = _once(board, capsys, "--project", "garden")
        assert first["basis"] == "snapshot" and first["state"] == "ready"
        (row,) = first["items"]
        assert row["reply"]["id"] == "ev_reply1"
        assert not board.file.folder.exists()
        other = _once(board, capsys, "--unclassified")
        assert [item["project"] for item in other["items"]] == ["maple"]
        assert set(board.hub.data_dir.iterdir()) == before
        assert baseline == checkpoint()
    _scan(board)
    expected = _view(board, owner=True, project="garden")["items"][0]
    board.mutate(expected["task_id"], Mutation(op="ignore", version=expected["version"]))
    baseline = board.file.path.read_bytes()
    check = _once(board, capsys)
    assert check["basis"] == "inventory" and not check["items"]
    assert board.file.path.read_bytes() == baseline


def test_snapshot_against_pre_index_schema_is_not_a_migration(board, capsys):
    _pair(board)
    with board.hub._tx(True) as db:
        for event in ("insert", "delete", "update"):
            db.execute("DROP TRIGGER IF EXISTS context_track_" + event)
        db.execute("DROP TABLE context_cursor_key")
        db.execute("DROP TABLE context_changes")
        before = db.execute("PRAGMA schema_version").fetchone()[0]
    assert _once(board, capsys)["items"]
    with board.hub._tx(False) as db:
        assert db.execute("PRAGMA schema_version").fetchone()[0] == before
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='context_cursor_key'").fetchall()
    assert not board.file.folder.exists()


@pytest.mark.parametrize("change", ["privacy", "pause", "capture", "invalid", "owner", "cap"])
def test_interrupted_or_incomplete_snapshots_return_no_quotes(board, capsys, monkeypatch, change):
    from context_hub import todo_attention, todo_inventory

    _, answer = _pair(board)
    scan = todo_inventory.scan_batch

    def advance(*args, **kwargs):
        result = scan(*args, **kwargs)
        if change == "privacy":
            board.hub.update_raw_privacy(answer, "local_only")
        elif change == "pause":
            (board.hub.data_dir / "agent_pause_snapshot.json").write_text('{"paused":true}')
        elif change in {"capture", "invalid"}:
            (board.hub.data_dir / "privacy_pause.json").write_text('{"paused":true}' if change == "capture" else "{")
        elif change == "owner":
            with board.file.change():
                pass
        return result

    monkeypatch.setattr(todo_inventory, "scan_batch", advance)
    if change == "cap":
        monkeypatch.setattr(todo_attention, "_MAX_BATCHES", 0)
    result = _once(board, capsys)
    expected = {"pause": "paused", "capture": "paused", "invalid": "paused", "cap": "needs_scan"}
    assert result["state"] == expected.get(change, "changed")
    assert not list(board.hub.data_dir.glob("privacy_pause.json.corrupt-*"))
    assert not result["items"] and answer not in json.dumps(result)
    if change != "owner":
        assert not board.file.folder.exists()


def test_snapshot_skips_operational_rendering_but_still_honors_barriers(board, capsys, monkeypatch):
    from context_hub.context_stream import RawContext

    start = now_ms() - HOUR
    for i in (1, 2, 3):
        session = f"sample-{i}"
        _turn(board, "ask" + str(i), start, owner=True, session=session,
              text=f"FERN-{i + 20} 请你准备图样。")
        _turn(board, "activity" + str(i), start + 10, session=session, ctx={"has_tool_calls": True})
        if i == 2:
            _turn(board, "hidden", start + 20, session=session, tier="local_only")
        _turn(board, "reply" + str(i), start + 30, session=session)
        if i == 3:
            _turn(board, "activity4", start + 40, session=session, ctx={"role": "tool"})
    board.hub.ingest_event({
        "id": "ev_visit", "source": "browser", "kind": "page_visit", "t_start": start,
        "privacy": {"tier": "shareable"}, "content": {"text": "reading"},
        "provenance": {"connector": "test-pages", "source_id": "visit"},
    })
    seen = set()
    original = RawContext._record

    def record(self, row, **kwargs):
        seen.add(row["id"])
        return original(self, row, **kwargs)

    monkeypatch.setattr(RawContext, "_record", record)
    initial = _once(board, capsys)
    assert [row["reply"]["id"] for row in initial["items"]] == ["ev_reply1"]
    unnecessary = {"ev_activity1", "ev_activity2", "ev_activity3", "ev_activity4", "ev_visit"}
    assert seen.isdisjoint(unnecessary)
    _scan(board)
    assert unnecessary <= seen
    assert _view(board)["items"] == initial["items"]


def test_distinct_requests_in_one_turn_use_source_order_not_random_task_ids(board, capsys, monkeypatch):
    from context_hub import todo_model

    end = now_ms() - HOUR
    first = "请你准备第一版图样。"
    _turn(board, "ask", end - 1000, owner=True, text=first + "请你整理原稿和封面。")
    _turn(board, "reply", end)
    # The temporary inventory assigns new task identities on each scan.
    ids = iter(["z", "a", "a", "z"])
    monkeypatch.setattr(todo_model, "new_ulid", lambda prefix: prefix + next(ids))
    a = _once(board, capsys)["items"]
    b = _once(board, capsys)["items"]
    assert a == b
    assert len(a) == 1 and a[0]["request"]["quote"] == first
    assert a[0]["request"]["partial"]


def test_snapshot_withdrawn_database_stops_without_reading_removed_file(board, capsys, monkeypatch):
    from context_hub import todo_inventory

    _pair(board)
    real = todo_inventory.scan_batch

    def move(*args, **kwargs):
        result = real(*args, **kwargs)
        db = board.hub.db_path
        db.rename(db.with_suffix(".aside"))
        return result

    monkeypatch.setattr(todo_inventory, "scan_batch", move)
    page = _once(board, capsys)
    assert page["state"] == "changed" and not page["items"]
    assert not board.hub.db_path.exists() and not board.file.folder.exists()


def test_snapshot_uses_no_board_file_even_in_a_temporary_directory(board, capsys, monkeypatch):
    _pair(board)

    def fail(*args, **kwargs):
        pytest.fail("snapshot touched file-backed inventory")

    monkeypatch.setattr(type(board.file), "change", fail)
    monkeypatch.setattr(type(board.file), "read", fail)
    assert len(_once(board, capsys)["items"]) == 1


@pytest.mark.parametrize("flag", ["{}", '{"paused":1}', '{"paused_until_ms":true}', '{"paused_until_ms":null}'])
def test_snapshot_malformed_capture_policy_cannot_release_a_quote(board, capsys, flag):
    _pair(board)
    path = board.hub.data_dir / "privacy_pause.json"
    path.write_text(flag)
    result = _once(board, capsys)
    assert result["state"] == "paused" and result["items"] == []
    assert path.read_text() == flag and not list(path.parent.glob("privacy_pause.json.corrupt-*"))


@pytest.mark.parametrize("key", ["early", "zlate"])
def test_tied_backfill_clears_a_decision_on_delta_and_on_rebuild(board, key):
    at = now_ms() - HOUR
    _turn(board, "question", at, owner=True, text="FERN-42 请你准备图样。")
    _turn(board, "reply", at + 1000, text="需要你确认页码。")
    _scan(board)
    assert _view(board)["items"][0]["reason"] == "decision"
    _turn(board, key, at, text="另一条答复。")

    def projection():
        _scan(board)
        assert not _view(board)["items"]
        item, = board.listing(history=True)["items"]
        assert not item["can_dispatch"] and not item["progress"]
        return item["latest"], item["status"], item["progress"]

    incremental = projection()
    board.scan(restart=True)
    assert projection() == incremental
