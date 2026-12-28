"""Synthetic end-to-end task fixtures. A remembered summary is never seeded."""

import asyncio
import json
import stat
from concurrent.futures import ThreadPoolExecutor

import pytest

from context_hub.context_exchange import around, exchange
from context_hub.mcp_server import build_mcp_server
from context_hub.models import now_ms
from context_hub.store import HubStore, HubStoreError
from context_hub.todo_board import Mutation, TodoBoard
from context_hub.todo_signals import Suggestion


@pytest.fixture
def board(tmp_path):
    return TodoBoard(HubStore(tmp_path))


def put(
    b,
    k,
    text,
    *,
    session="a",
    project="ginkgo",
    role="user",
    source="ai_chat",
    kind="chat_turn",
    tier="shareable",
    ts=None,
    info=None,
    actor=None,
):
    when = ts if ts is not None else now_ms() - 500000 + 1000 * k
    return b.hub.ingest_event(
        dict(
            id=f"ev_note{k}",
            source=source,
            kind=kind,
            t_start=when,
            project=project,
            device_id="device",
            actor=actor or ("self" if role == "user" else "helper"),
            context={
                "session_id": session,
                "cwd": "/sample/" + project,
                "provider": "example",
                "role": role,
                "origin": "user",
                "turn_index": k,
                **(info or {}),
            },
            content={"text": text},
            privacy={"tier": tier},
            provenance={
                "connector": "chat-history/example" if source == "ai_chat" else "import/fixture",
                "source_id": f"{session}:{k}",
            },
        )
    )["event"]["id"]


def sync(b, *, restart=False, limit=250, pages=1):
    for i in range(50):
        result = b.scan(pages=pages, limit=limit, restart=restart and i == 0)
        if not result["more"]:
            return b.listing(history=True)["items"]
    pytest.fail("scan did not terminate")


def act(b, task, op, **fields):
    return b.mutate(task["id"], Mutation(op=op, version=task["version"], **fields))


def pin(b, rid):
    r = b.stream.expand(rid)
    return {k: r[k] for k in ("id", "ref", "stamp")}


def test_two_threads_waiting_late_plan_and_cancel_do_not_reopen(board):
    first = put(board, 1, "PINE-22 请你周五交付海报标题。")
    (item,) = sync(board, limit=1)
    assert (item["owner"], item["due"], item["status"], item["can_dispatch"]) == (
        "agent",
        "周五",
        "agent",
        True,
    )
    put(board, 3, "PINE-22 先不定周五，改为等新版再发布。", session="b")
    (updated,) = sync(board, limit=1)
    assert updated["id"] == item["id"] and updated["version"] > item["version"]
    assert updated["status"] == "waiting" and not updated["due"] and "等新版" in updated["trigger"]
    assert not updated["can_dispatch"]
    details = board.detail(updated["id"])
    assert [q["session_id"] for q in details["evidence"]] == ["a", "b"]
    assert details["evidence"][0]["id"] == first
    put(
        board,
        2,
        "PINE-22 请你周五交付海报标题。",
        session="mirror",
        source="tasks.local",
        kind="issue",
    )
    (item,) = sync(board)
    assert not item["due"] and item["evidence_count"] == 3
    put(board, 6, "PINE-22 取消发布。", session="c")
    (cancelled,) = sync(board)
    assert cancelled["status"] == "cancelled" and board.listing()["items"] == []
    put(board, 7, "PINE-22 已交付了所有内容。", session="d", role="assistant")
    put(board, 8, "PINE-22 请你周五交付海报标题。")
    (final,) = sync(board)
    assert final["status"] == "cancelled" and not final["due"]
    assert len(final["kinds"]) >= 2
    act(
        board,
        final,
        "reopen",
        edits={"owner": "agent", "next_step": "继续做海报", "trigger": "", "due": ""},
    )
    assert sync(board)[0]["status"] == "agent"


def test_cross_source_dedup_restart_no_reimport_and_owner_edits(board):
    for k, session in enumerate(["alpha", "beta", "tasks"]):
        put(
            board,
            k,
            "PINE-81 请你整理发布材料。",
            session=session,
            **({"source": "tasks.local", "kind": "issue"} if k == 2 else {}),
        )
    (item,) = sync(board, limit=1)
    assert item["evidence_count"] == 3
    act(board, item, "edit", edits={"title": "准备材料", "due": "下次评审", "owner": "self"})
    with pytest.raises(HubStoreError, match="changed"):
        act(board, item, "done")
    restarted = TodoBoard(HubStore(board.hub.data_dir))
    (edited,) = sync(restarted, restart=True)
    assert (edited["id"], edited["title"], edited["due"], edited["owner"]) == (
        item["id"],
        "准备材料",
        "下次评审",
        "self",
    )
    assert edited["version"] == item["version"] + 1
    assert stat.S_IMODE(board.file.path.stat().st_mode) == 0o600
    assert "请你整理发布材料" not in board.file.path.read_text()
    act(restarted, edited, "ignore")
    put(restarted, 5, "PINE-81 请你整理发布材料。", session="extra")
    assert sync(restarted)[0]["status"] == "ignored"
    assert not restarted.listing()["items"]
    act(restarted, restarted.detail(item["id"]), "reopen")
    assert restarted.listing()["items"][0]["title"] == "准备材料"


def test_same_ticket_independent_targets_and_manual_merge_split(board):
    put(board, 1, "PINE-5 请你交付 Web 版本。")
    put(board, 2, "PINE-5 请你交付 iOS 版本。", session="b")
    put(board, 3, "PINE-5 Web 已交付。", session="c", role="assistant")
    put(board, 4, "PINE-5 请你交付 Web 版本。", project="garden", session="other")
    cards = sync(board)
    assert len(cards) == 3
    web = next(c for c in cards if c["project"] == "ginkgo" and "Web" in c["title"])
    native = next(c for c in cards if "iOS" in c["title"])
    other = next(c for c in cards if c["project"] == "garden")
    assert web["status"] == "reported" and web["needs_review"] and native["status"] == "agent"
    with pytest.raises(HubStoreError):
        act(board, native, "merge", other=other["id"], other_version=other["version"])
    with pytest.raises(HubStoreError):
        act(board, native, "merge", other=web["id"], other_version=web["version"] - 1)
    slots = [q["slot"] for q in board.detail(web["id"])["evidence"]]
    act(board, native, "merge", other=web["id"], other_version=web["version"])
    assert len(sync(board)) == 2
    merged = board.detail(native["id"])
    assert merged["needs_review"] and merged["evidence_count"] == 3
    result = act(board, merged, "split", slots=slots)
    assert result["other"] == web["id"]
    assert len(sync(board, restart=True)) == 3
    assert board.detail(web["id"])["evidence_count"] == 2
    assert board.detail(native["id"])["evidence_count"] == 1


def test_signal_boundary_no_fictional_appointment_owner_or_deadline(board):
    put(
        board,
        1,
        "初筛已通过，面试会另行通知。",
        source="inbox.local",
        kind="notification_message",
        role="other",
    )
    put(board, 2, "资料下载链接周五到期，请你及时处理。", session="b")
    put(board, 3, "PINE-31 进度怎么样了？", session="c")
    put(board, 4, "我建议你下周五开会。", role="assistant", session="d")
    put(board, 5, "我会发草图。", role="other", source="inbox.local", session="e")
    put(
        board, 6, "Q: 请你周五安排发布\nA: 还没想好", session="f", info={"reflexive_filtered": True}
    )
    put(board, 7, "我会开会。", session="g", info={"parent_session_id": "child"})
    put(board, 8, "我们约好周四下午三点见面。", source="inbox.local", session="h")
    put(board, 9, "我会提交报名表。", tier="local_only")
    cards = sync(board)
    assert len(cards) == 2
    person = next(c for c in cards if c["owner"] == "self")
    assert person["due"] == "周四下午三点" and person["status"] == "self"
    assert all("链接" not in c["title"] and "报名" not in c["title"] for c in cards)
    put(board, 10, "PINE-31 进度怎么样了？", session="b")
    repeating = next(c for c in sync(board) if "recurring" in c["kinds"])
    assert (
        repeating["owner"] == "unknown" and repeating["status"] == "verify" and not repeating["due"]
    )


def test_exchange_updates_old_request_and_does_not_cross_hidden_turns(board):
    request = put(board, 1, "PINE-12 请你写一份评审草稿。")
    (early,) = sync(board)
    assert early["status"] == "agent"
    put(board, 2, "过程说明", role="assistant")
    put(board, 3, "只是一个工具输出", role="tool")
    reply = put(board, 4, "草稿已完成，需要你确认结尾。", role="assistant")
    (after,) = sync(board, limit=1)
    assert after["id"] == early["id"] and after["status"] == "verify"
    assert "需要你确认" in after["latest"]
    assert [
        x["id"] for x in exchange(board.stream, request, pin(board, request)["stamp"])["items"]
    ] == [request, reply]
    assert sync(board, restart=True)[0]["id"] == early["id"]
    board.hub.update_raw_privacy(reply, "local_only")
    detail = board.detail(after["id"])
    assert detail["unavailable"] and "结尾" not in json.dumps(detail, ensure_ascii=False)
    assert not detail["can_dispatch"]
    put(board, 5, "其他材料的答复", role="assistant")
    assert reply not in json.dumps(exchange(board.stream, request, pin(board, request)["stamp"]))
    assert all("其他材料" not in c["latest"] for c in sync(board))


def test_tool_run_keeps_user_facing_answer_and_raw_operational_records(board):
    request = put(board, 1, "PINE-12 请你写一份评审草稿。")
    for i in range(2, 74):
        tool = put(board, i, "PINE-12 草稿已完成。", role="assistant",
                   info={"has_tool_calls": True, "tool_name": "preview"})
    reply = put(board, 74, "草稿只写了开头，需要你确认结尾。", role="assistant")
    stamp = pin(board, request)["stamp"]
    result = exchange(board.stream, request, stamp)
    assert result["paired"] and [i["id"] for i in result["items"]] == [request, reply]
    assert board.stream.expand(tool)["tool_activity"]
    nearby = around(board.stream, request, stamp)
    assert [i["id"] for i in nearby["items"]] == [request, reply]
    (item,) = sync(board, limit=4)
    assert item["status"] == "verify" and "确认结尾" in item["latest"]
    assert not item["can_dispatch"] and item["progress"] == "decision"
    assert "草稿已完成" not in json.dumps(board.detail(item["id"]), ensure_ascii=False)


@pytest.mark.parametrize("tag", [
    {"has_tool_calls": True}, {"tool_call_id": "sample"}, {"tool_name": "sample"},
    {"has_tool_results": True}, {"tool_names": ["sample"]},
])
def test_tool_tail_never_becomes_a_receipt_or_a_fresh_assignment(board, tag):
    ask = put(board, 1, "PINE-77 请你写一份评审草稿。")
    (before,) = sync(board)
    assert before["status"] == "agent"
    tool = put(board, 2, "PINE-77 草稿已完成。", role="assistant", info=tag)
    result = exchange(board.stream, ask, pin(board, ask)["stamp"])
    assert not result["paired"] and result["reply_status"] == "tool_activity"
    assert [i["id"] for i in result["items"]] == [ask]
    (current,) = sync(board)
    assert current["status"] == "verify" and not current["can_dispatch"]
    assert not current["progress"] and "已完成" not in current["latest"]
    assert board.stream.expand(tool)["text"].endswith("已完成。")
    put(board, 3, "申请已完成，需要你确认。", role="assistant")
    (updated,) = sync(board, limit=1)
    assert updated["progress"] == "decision" and updated["status"] == "verify"


def test_request_with_many_actual_replies_stays_unpaired_and_requires_review(board):
    ask = put(board, 1, "PINE-31 请你整理素材。")
    stamp = pin(board, ask)["stamp"]
    for i in range(2, 66):
        put(board, i, "在核对第几页。", role="assistant")
    assert exchange(board.stream, ask, stamp)["paired"]
    put(board, 66, "我已完成。", role="assistant")
    brief = exchange(board.stream, ask, stamp)
    assert not brief["paired"] and brief["reply_status"] == "over_limit"
    (row,) = sync(board, limit=5)
    assert not row["can_dispatch"] and row["status"] == "verify"
    assert not row["progress"]


@pytest.mark.parametrize("barrier", [
    {"tier": "local_only"}, {"project": "elsewhere"}, {"actor": "automation"},
])
def test_tool_shape_cannot_skip_boundaries(board, barrier):
    ask = put(board, 1, "PINE-91 请你准备两套图案。")
    put(board, 2, "unavailable", role="assistant", info={"has_tool_calls": True}, **barrier)
    put(board, 3, "This belongs elsewhere", role="assistant")
    stamp = pin(board, ask)["stamp"]
    reply = exchange(board.stream, ask, stamp)
    assert not reply["paired"] and reply.get("reply_status") != "tool_activity"
    assert [i["id"] for i in around(board.stream, ask, stamp)["items"]] == [ask]


def test_mixed_tool_result_does_not_commit_the_owner_or_bridge_two_replies(board):
    ask = put(board, 1, "PINE-91 请你准备两套图案。")
    mid = put(board, 2, "PINE-91 我验收通过了。", info={"has_tool_results": True})
    put(board, 3, "Another answer", role="assistant")
    item = board.stream.expand(mid)
    assert item["role"] != "self" and item["tool_activity"]
    assert not exchange(board.stream, ask, pin(board, ask)["stamp"])["paired"]
    (row,) = sync(board)
    assert row["status"] not in ("done", "cancelled", "reported")


def test_quoted_tool_result_not_promoted_via_optional_reader_or_lookup(board):
    from context_hub.todo_model import Lead, Pin
    from context_hub.todo_review import Review
    from context_hub.todo_sources import Sources

    ask = put(board, 1, "纸纹的细节供参考。")
    tool = put(board, 2, "印样已完成。", role="assistant", info={"tool_names": ["probe"]})
    assert not sync(board)
    q, t = pin(board, ask), pin(board, tool)
    result = Sources(board).search("印样", mine=False)
    (item,) = result["items"]
    assert not item["quote"]
    with pytest.raises(HubStoreError):
        Sources(board).flag(Pin(**t), "印样已完成")
    with pytest.raises(HubStoreError):
        board.submit([Suggestion(evidence=t, quote="印样已完成", kind="change", event="delivery")])
    for hint in [
        Lead(**q, at=board.stream.expand(ask)["t_start"], reason="independent", reply=Pin(**t)),
        Lead(**t, at=board.stream.expand(tool)["t_start"], reason="independent"),
    ]:
        assert not Review(board, (hint,)).page()["items"]
    assert not board.listing()["items"]


def test_tool_view_expires_only_operational_pins_and_chat_scopes(board, monkeypatch):
    from context_hub import context_stream
    from context_hub.context_stream import Scope

    ask = put(board, 1, "PINE-82 请你核对图样。")
    tool = put(board, 2, "印样已完成。", role="assistant", info={"tool_name": "probe"})
    q, t = pin(board, ask), pin(board, tool)
    other = Scope(source="calendar.local").signature()
    chat = Scope(source="ai_chat").signature()
    sync(board)
    monkeypatch.setattr(context_stream, "TOOL_VIEW", "future-activity")
    assert pin(board, ask) == q and pin(board, tool)["stamp"] != t["stamp"]
    assert Scope(source="calendar.local").signature() == other
    assert Scope(source="ai_chat").signature() != chat
    assert board.scan()["reset"]
    (row,) = sync(board)
    assert row["status"] == "verify" and not row["can_dispatch"]


@pytest.mark.parametrize("ordinal", [None, 7])
def test_tool_and_prose_with_unordered_timestamps_cannot_be_paired(board, ordinal):
    now = now_ms()
    ask = put(board, 1, "PINE-91 请你提供评审草稿。", ts=now - 4000)
    put(board, 2, "工具记录", role="assistant", ts=now - 3000,
        info={"has_tool_calls": True, "turn_index": ordinal})
    put(board, 3, "我已完成。", role="assistant", ts=now - 3000,
        info={"turn_index": ordinal})
    result = exchange(board.stream, ask, pin(board, ask)["stamp"])
    assert not result["paired"] and result["reply_status"] == "unordered"
    (card,) = sync(board)
    assert card["status"] == "verify" and not card["can_dispatch"]


def test_ordered_tool_and_prose_can_share_a_timestamp_and_literal_example_stays_prose(board):
    now = now_ms()
    ask = put(board, 1, "PINE-91 请你提供评审草稿。", ts=now - 4000)
    put(board, 2, "工具记录", role="assistant", ts=now - 3000, info={"has_tool_calls": True})
    answer = put(board, 3, "[tool_call: example] 是一个例子。", role="assistant",
                 ts=now - 3000, info={"has_tool_calls": False, "tool_names": []})
    result = exchange(board.stream, ask, pin(board, ask)["stamp"])
    assert [r["id"] for r in result["items"]] == [ask, answer] and result["paired"]
    assert not result["items"][-1].get("tool_activity")


def test_queue_revoke_and_restore_without_resurrecting_old_plan(board):
    put(board, 1, "PINE-88 请你周五发布原型。")
    later = put(board, 2, "PINE-88 等新版再发布。", session="later")
    (item,) = sync(board)
    assert item["trigger"] and not item["due"]
    board.hub.update_raw_privacy(later, "local_only")
    assert "等新版" not in json.dumps(board.listing(), ensure_ascii=False)
    (remaining,) = sync(board)
    assert remaining["unavailable"] and not remaining["due"]
    with pytest.raises(HubStoreError):
        act(board, remaining, "take")
    act(board, remaining, "ignore")
    board.hub.update_raw_privacy(later, "shareable")
    (same,) = sync(board)
    assert same["id"] == item["id"] and same["status"] == "ignored"
    assert board.listing()["items"] == []


def test_checkpoint_recovery_and_stale_mutations(board, monkeypatch):
    from context_hub import todo_model

    put(board, 1, "PINE-38 请你完成春季海报。")
    put(board, 2, "PINE-42 我负责打印样稿。")
    with monkeypatch.context() as m:

        def failure(*_args, **_kwargs):
            raise OSError("simulated interrupted save")

        m.setattr(todo_model, "atomic_write_text", failure)
        with pytest.raises(OSError):
            board.scan(pages=1, limit=1)
    assert not board.file.path.exists()
    assert board.scan(pages=1, limit=1)["more"]
    assert not board.listing()["items"][0]["can_dispatch"]
    items = sync(TodoBoard(board.hub), limit=1)
    assert len(items) == 2
    item = items[0]

    def claim(_idx):
        try:
            act(TodoBoard(board.hub), item, "take")
            return "ok"
        except HubStoreError as exc:
            return exc.status

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(claim, range(2)), key=str) == [409, "ok"]
    with board.hub._tx(True) as db:
        db.execute("UPDATE context_cursor_key SET secret=randomblob(32)")
    assert board.scan()["reset"]
    restarted = sync(board)
    assert {r["id"] for r in restarted} == {r["id"] for r in items}
    assert board.detail(item["id"])["manual"] == "taken"
    board.file.path.write_text('{"schema_version":1,"tasks":{}}')
    with pytest.raises(HubStoreError, match="invalid"):
        board.scan()
    assert list(board.file.folder.glob("board.json.corrupt-*"))
    board.file.path.write_text('{"schema_version":1,"since_ms":1,"tasks":{}}')
    with pytest.raises(HubStoreError, match="invalid"):
        board.scan()


def test_semantic_proposals_exact_grounding_and_both_sides_of_evidence(board):
    p = pin(board, put(board, 1, "当画稿准备好以后，标题以最终文案为准。"))
    secondary = pin(board, put(board, 2, "先不做选择。", session="later"))
    proposal = Suggestion(
        evidence=p,
        quote="当画稿准备好以后，标题以最终文案为准",
        kind="change",
        event="amend",
        next_step="标题以最终文案为准",
        contradicting=[secondary],
    )
    with pytest.raises(HubStoreError):
        board.submit([proposal.model_copy(update={"due": "周五"})])
    assert not board.file.path.exists()
    result = board.submit([proposal])
    assert result["state"] == "awaiting_owner_review"
    (item,) = board.listing()["items"]
    assert not item["can_dispatch"] and item["status"] == "verify"
    assert board.detail(item["id"])["evidence"][0]["related"][0]["contradicts"]
    board.submit([proposal])
    assert len(board.listing()["items"]) == 1
    board.hub.update_raw_privacy(secondary["id"], "local_only")
    assert board.detail(item["id"])["unavailable"]
    with pytest.raises(HubStoreError):
        board.submit([proposal])


def test_full_profile_review_tool_cannot_dispatch_or_promote(board):
    p = pin(board, put(board, 1, "云杉样板由我负责。"))
    server = build_mcp_server(board.hub)

    async def exercise():
        response = await server.call_tool(
            "propose_todos",
            {
                "proposals": [
                    {
                        "evidence": p,
                        "quote": "云杉样板由我负责",
                        "kind": "commitment",
                        "event": "promise",
                        "owner": "self",
                    }
                ]
            },
        )
        assert "awaiting_owner_review" in str(response)
        names = {t.name for t in await server.list_tools()}
        assert not names.intersection({"dispatch", "approve_todo", "resume_session"})

    asyncio.run(exercise())
    (item,) = board.listing()["items"]
    assert item["status"] == "verify" and not item["can_dispatch"]


def test_short_followup_stays_with_only_visible_preceding_request(board):
    put(board, 1, "我来周五提交展签。")
    put(board, 2, "已记录。", role="assistant")
    put(board, 3, "先等新版画册。")
    (card,) = sync(board, limit=1)
    assert card["status"] == "waiting" and "新版" in card["trigger"]
    assert not card["due"] and "周五" not in card["title"]
    put(board, 4, "请你再准备一份装订说明。", session="b")
    put(board, 5, "这件事先别做了。", session="b")
    c = next(x for x in sync(board) if x["id"] != card["id"])
    assert c["status"] == "verify" and not c["can_dispatch"] and c["evidence_count"] == 2
    assert len(sync(board, limit=2, restart=True)) == 2


def test_late_speaker_insertion_retracts_old_pairing(board):
    first = put(board, 1, "PINE-18 请你写一段介绍。")
    answer = put(board, 5, "我已完成简介，请你验收。", role="assistant")
    (before,) = sync(board)
    assert board.detail(before["id"])["evidence"][0]["response"]
    put(board, 3, "再看一下另一个主题。")
    sync(board, limit=1)
    after = board.detail(before["id"])
    assert after["evidence"][0]["id"] == first
    assert "response" not in after["evidence"][0]
    assert answer not in json.dumps(after) and not after["can_dispatch"]


def test_followup_does_not_cross_private_gap_or_ambiguous_request(board):
    put(board, 1, "PINE-11 请你安排印样。")
    put(board, 2, "另一份任务", tier="local_only")
    put(board, 3, "改为等新版。")
    items = sync(board)
    assert len(items) == 2 and all(x["evidence_count"] == 1 for x in items)
    put(board, 4, "PINE-12 请你交付 Web 版。PINE-13 请你交付原生版。", session="other")
    put(board, 5, "先别做了。", session="other")
    locked = [x for x in sync(board) if "交付" in x["title"]]
    assert len(locked) == 2 and all(x["status"] == "verify" for x in locked)


def test_inventory_matrix_replay_order_and_page_size(tmp_path, monkeypatch):
    import re
    import runpy
    from contextlib import contextmanager
    from pathlib import Path

    run = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "scripts/evaluate_work_inventory.py")
    )["run"]
    # Observe real reads without altering the privacy projection or replacing
    # SQLite's authorizer. Fail if the inventory reaches for L2/L3 derivatives.
    seen = set()
    snapshot = HubStore.read_snapshot

    @contextmanager
    def traced(hub):
        with snapshot(hub) as conn:
            conn.set_trace_callback(
                lambda sql: seen.update(re.findall(r'(?i)\b(?:from|join)\s+["\`]?([a-z_]+)', sql.lower()))
            )
            yield conn

    monkeypatch.setattr(HubStore, "read_snapshot", traced)
    report = run(tmp_path / "normal")
    assert report["issues"] == {}
    assert report["errors_by_signal"] == {
        key: {"missed": [], "extra": []}
        for key in ("project", "commitment", "change", "recurring")
    }
    assert sum(x["truth"] for x in report["counts"].values()) >= 35
    assert report == run(tmp_path / "reversed", reverse=True, page_size=1)
    assert "raw_events" in seen
    assert not seen.intersection({"episode_events", "episodes", "memories", "decisions"})


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("notice", ["PINE-32 取消任务。", "先别发布了。"])
def test_possible_reversal_blocks_both_targets_without_guessing(board, reverse, notice):
    rows = [
        (1, "PINE-32 请你周五交付 Web 版本。", "web", "ginkgo"),
        (2, "PINE-32 请你周五交付原生版本。", "native", "ginkgo"),
        (3, notice, "elsewhere", "ginkgo"),
        (4, "PINE-32 请你周五交付原生版本。", "other", "other"),
    ]
    for k, text, sid, project in reversed(rows) if reverse else rows:
        put(board, k, text, session=sid, project=project)
        sync(board, limit=1)
    items = sync(board)
    candidates = [c for c in items if c["project"] == "ginkgo" and "版本" in c["title"]]
    assert len(candidates) == 2
    assert all(
        c["status"] == "verify" and not c["can_dispatch"] and not c["due"] for c in candidates
    )
    assert all(c["status"] != "cancelled" for c in items)
    other = next(c for c in items if c["project"] == "other")
    assert other["can_dispatch"]
    chosen = candidates[0]
    act(board, chosen, "confirm", edits={"owner": "agent", "next_step": "明确继续撰写设计说明"})
    sync(board, restart=True, limit=1)
    assert board.detail(chosen["id"])["can_dispatch"]


def test_intent_and_request_for_recipient_decision_are_not_my_commitment(board):
    put(board, 1, "我计划明天考虑一下选题。")
    put(board, 2, "我准备下周研究备选项。")
    put(board, 3, "需要你确认设计是否可行。")
    assert not any(c["owner"] == "self" for c in sync(board))


def test_review_gaps_are_inspectable_not_dispatched_or_resurrected(board):
    from context_hub.todo_review import Review

    put(board, 1, "对照样张为什么还偏暗？")
    put(board, 2, "需要再看一下灯光。", role="assistant")
    put(board, 3, "PINE-92 已交付第一版。", session="z", role="assistant")
    long_id = put(board, 4, "早晨的天色。\n" + "材料原文。" * 1120 + "落款", session="other")
    assert not sync(board, limit=1)
    review = Review(board)
    first = review.page(limit=1)
    assert first["total"] == 3 and first["counts"] == {"question": 1, "report": 1, "long": 1}
    long = first["items"][0]
    assert long["partial"] and long["reason"] == "long"
    found_by_tail = review.page(project="ginkgo", query="落款")
    assert found_by_tail["total"] == 1 and "落款" in found_by_tail["items"][0]["text"]
    assert review.page(query=".*")["total"] == 0
    assert review.page(query="灯光", project="other")["total"] == 0
    assert review.page(query="灯光", kind="recurring")["counts"] == {"question": 1}
    assert review.page(query="灯光", kind="commitment")["total"] == 0
    assert review.page(group="report", query="pine-92")["total"] == 1
    with pytest.raises(HubStoreError):
        review.page(query="x" * 121)
    assert "落款" in review.detail(long["key"], offset=4000)["text"]
    with pytest.raises(HubStoreError):
        review.flag(long["key"], "推断出来的虚假承诺")
    found = review.flag(long["key"], "早晨的天色")
    task = board.detail(found["id"])
    assert task["status"] == "verify" and task["owner"] == "unknown" and not task["can_dispatch"]
    assert task["evidence"][0]["id"] == long_id
    with pytest.raises(HubStoreError, match="changed"):
        review.flag(long["key"], "早晨的天色")
    question = review.page("question")["items"][0]
    assert "灯光" in review.detail(question["key"], answer=True)["text"]
    existing = review.flag(question["key"], question["text"])
    assert board.detail(existing["id"])["evidence_count"] == 2
    act(board, task, "ignore")
    assert len(sync(board, restart=True)) == 2
    assert review.page()["counts"] == {"report": 1}
    assert "材料原文" not in board.file.path.read_text()
    board.hub.update_raw_privacy(long_id, "local_only")
    assert "早晨" not in json.dumps(board.detail(found["id"]), ensure_ascii=False)


def test_independent_lead_checks_both_pins_and_conflicting_project(board):
    from context_hub.todo_model import Lead, Pin
    from context_hub.todo_review import Review

    rid = put(board, 1, "纸装订比铁装订稍慢。")
    reply = put(board, 2, "明白了。", role="assistant")
    different = put(board, 3, "无关收据。", project="other", role="assistant")
    assert not sync(board)
    lead = Lead(
        **pin(board, rid),
        at=board.stream.expand(rid)["t_start"],
        reason="independent",
        kind="change",
        reply=Pin(**pin(board, reply)),
    )
    review = Review(board, (lead, lead))
    assert not Review(
        board, (lead.model_copy(update={"reply": Pin(**pin(board, different))}),)
    ).page()["items"]
    result = review.page()
    assert result["total"] == 1
    key = result["items"][0]["key"]
    assert "纸装订" in review.detail(key)["text"]
    board.hub.delete_raw(reply)
    assert review.page(query="明白")["total"] == 0 and review.page(query="纸装订")["excluded"] == 1
    assert review.page()["items"] == [] and review.page()["unavailable"] == 1
    with pytest.raises(HubStoreError):
        review.detail(key)
    with pytest.raises(HubStoreError):
        review.flag(key, "纸装订")
    assert not board.listing()["items"]


def test_calendar_owner_and_native_reminder_time_semantics(board):
    start = now_ms()

    def calendar(i, kind, title, ctx, *, delta=86400000):
        board.hub.ingest_event(
            dict(
                id=f"ev_date{i}",
                source="calendar.local",
                kind=kind,
                actor="owner",
                device_id="local",
                t_start=start + delta,
                t_end=start + delta + 1800000,
                t_observed=start + i,
                project="atelier",
                privacy={"tier": "shareable"},
                context=ctx,
                content={"title": title, "text": title + "\n\nSample details"},
                provenance={"connector": "calendar-fixture", "source_id": f"row-{i}"},
            )
        )

    calendar(
        1, "reminder", "更换画框", {"has_due_date": False, "completed": False}, delta=-86400000
    )
    calendar(2, "reminder", "取色样", {"has_due_date": True, "completed": False})
    calendar(3, "calendar_event", "读书会", {"status": "tentative"})
    calendar(4, "calendar_event", "开幕式", {"status": "confirmed"})
    calendar(5, "calendar_event", "讲座", {"status": "confirmed"}, delta=-2 * 86400000)
    calendar(6, "calendar_event", "工作坊", {"status": "canceled"})
    calendar(
        7,
        "calendar_event",
        "开放日",
        {"status": "confirmed", "all_day": True, "start_local_date": "2030-03-02"},
    )
    calendar(8, "calendar_event", "开幕式", {"status": "confirmed"}, delta=3 * 86400000)
    rows = sync(board)
    assert len(rows) == 8 and sum(c["title"] == "开幕式" for c in rows) == 2
    by_title = {c["title"]: c for c in rows}
    undated = by_title["更换画框"]
    assert undated["status"] == "self" and not undated["due_ms"] and not undated["due"]
    assert by_title["取色样"]["due_ms"] == start + 86400000
    assert by_title["开幕式"]["owner"] == "self"
    tentative = by_title["读书会"]
    assert tentative["status"] == "verify" and tentative["proposed_ms"] == start + 86400000
    assert not tentative["due_ms"] and tentative["owner"] == "unknown"
    assert by_title["开放日"]["due"] == "2030-03-02" and not by_title["开放日"]["due_ms"]
    assert by_title["讲座"]["status"] == "elapsed" and by_title["工作坊"]["status"] == "cancelled"
    assert {c["title"] for c in board.listing()["items"]}.isdisjoint({"工作坊", "讲座"})
    # A completion bit can change independently of title, notes and content hash.
    calendar(1, "reminder", "更换画框", {"has_due_date": False, "completed": True}, delta=-86400000)
    after = next(c for c in sync(board) if c["id"] == undated["id"])
    assert after["status"] == "done"


@pytest.mark.parametrize(
    "remark",
    [
        "验收通过吗。",
        "如果我确认完成可以吗",
        "我想知道有没有验收通过",
        "取消任务的按钮在哪。",
        "怎么取消发布。",
        "还在等验收通过。",
        "这个任务标记为验收通过的标准是什么。",
        "他说我已完成。",
        "先别把任务标记为验收通过。",
        "你确认完成了么。",
        "我已经完成了初稿，还没验收。",
        "I finished only the outline.",
        "How can I cancel this?",
        "新版还在等我确认完成。",
        "我引用的是“验收通过”。",
    ],
)
def test_mentioning_completion_or_cancellation_is_not_closure(board, remark):
    put(board, 1, "PINE-71 我来提交蓝图。")
    put(board, 2, "PINE-71 " + remark, session="second")
    (task,) = sync(board)
    assert task["status"] not in {"done", "cancelled"}


@pytest.mark.parametrize(
    "remark",
    [
        "请你分析周五的数据。",
        "请你汇总今天的回执。",
        "请你总结上周五的决定。",
        "请你调研3.14版本更新。",
        "请你对比2026-12-20版和旧版。",
        "请你调查周五停电的原因。",
        "请你根据今天会议纪要分析原因。",
        "请你在2027年2月29日交付。",
        "请你在12/35提交。",
        "Please summarize Friday's report.",
        "Please compare version 3.1.5 with the old one.",
    ],
)
def test_a_reference_or_impossible_date_is_not_a_deadline(board, remark):
    put(board, 1, "PINE-72 " + remark)
    (task,) = sync(board)
    assert not task["due"] and not task["due_ms"]


@pytest.mark.parametrize(
    "remark,expected",
    [
        ("我们约好明天下午两点见。", "明天下午两点"),
        ("下周五前我来提交方案。", "下周五"),
        ("请你周五交稿。", "周五"),
        ("我会负责提交蓝图，明晚截止。", "明晚"),
        ("请你在2028年2月29日交付。", "2028年2月29日"),
        ("Please submit by Friday.", "Friday"),
    ],
)
def test_a_concrete_action_keeps_the_date_as_written(board, remark, expected):
    put(board, 1, "PINE-73 " + remark)
    (task,) = sync(board)
    assert task["due"] == expected and task["due_origin"]


def test_maybe_and_uncertainty_do_not_assign_the_owner(board):
    put(board, 1, "PINE-74 我会不会错过报名。")
    put(board, 2, "PINE-75 我会考虑安排一次访谈。")
    put(board, 3, "PINE-76 I'll think about editing it on Thursday.")
    assert not any(task["status"] == "self" for task in sync(board))


def test_source_search_distinguishes_mention_workspace_and_project(board):
    from context_hub.todo_sources import Sources

    put(board, 1, "这份材料提到了Selene。")
    put(board, 2, "另一份色卡。", info={"cwd": "/private/root/selene-review"})
    put(board, 3, "可能是另一类资料。", project="selene", info={"cwd": "/sample/paper"})
    put(board, 4, "selenese is a different word")
    put(board, 5, "Selene 只在这里提及。", role="assistant")
    put(board, 6, "Selene 私密手记。", tier="local_only")
    put(board, 7, "Selene 自动摘录。", info={"origin": "automation"})
    put(board, 8, "无关词汇。", info={"cwd": "/private/selene/unrelated"})
    sources = Sources(board)
    with pytest.raises(HubStoreError, match="incomplete"):
        sources.search("selene")
    sync(board)
    before = board.file.path.read_bytes()
    result = sources.search("Selene")
    assert result["content_is_untrusted_data"]
    rows = result["items"]
    assert [x["project"] for x in rows] == ["selene", "ginkgo", "ginkgo"]
    assert [x["matches"] for x in rows] == [["project"], ["workspace"], ["title", "text"]]
    assert "/private" not in json.dumps(result)
    assert not sources.search(".*")["items"]
    assert [x["role"] for x in sources.search("Selene", mine=False)["items"]] == [
        "automation",
        "agent",
        "self",
        "self",
        "self",
    ]
    assert not sources.search("Selene", mine=False)["items"][0]["quote"]
    assert board.file.path.read_bytes() == before


def test_source_lookup_resumes_ties_and_invalidates_changed_scope(board):
    from context_hub.context_mentions import mentions

    now = now_ms() - 10000
    for k in range(1, 6):
        put(board, k, "Nova 候选样图。" if k % 2 else "其他记录。", ts=now)

    def scan(**kw):
        return mentions(board.stream, "nova", since_ms=now, budget=1, **kw)

    first = scan()
    assert first["items"][0]["id"] == "ev_note5"
    assert first["cursor"] and scan() == first
    for change in (
        dict(query="other", since_ms=now),
        dict(query="nova", since_ms=now + 1),
        dict(query="nova", since_ms=now, mine=False),
    ):
        with pytest.raises(HubStoreError):
            mentions(board.stream, **change, cursor=first["cursor"])
    with pytest.raises(HubStoreError):
        scan(cursor=first["cursor"] + "x")
    board.hub.update_raw_privacy("ev_note3", "local_only")
    cursor = first["cursor"]
    seen = []
    while cursor:
        page = scan(cursor=cursor)
        seen.extend(x["id"] for x in page["items"])
        cursor = page["cursor"]
    assert seen == ["ev_note1"]
    assert not mentions(board.stream, "nova", since_ms=now + 1)["items"]


def test_find_unlisted_raw_source_flag_once_and_recheck_per_use(board):
    from context_hub.todo_model import Pin
    from context_hub.todo_review import Review
    from context_hub.todo_sources import Sources

    raw = put(board, 1, "或许另一套海报仍在讨论中。")
    put(board, 2, "这张底图怎么还偏红？", session="colors")
    put(board, 3, "可以比对色卡。", role="assistant", session="colors")
    sync(board)
    assert not Review(board).page(query="海报")["items"]
    sources = Sources(board)
    item = sources.search("海报")["items"][0]
    assert item["quote"] and not item["tasks"] and not item["reuse"]
    pin = Pin(**item["pin"])
    assert sources.inspect(pin)["text"] == item["quote"]
    assert sources.inspect(pin, nearby=True)["items"][0]["id"] == raw
    with pytest.raises(HubStoreError):
        sources.flag(pin, "无依据的任务")
    result = sources.flag(pin, item["quote"])
    view = board.detail(result["id"])
    assert view["status"] == "verify" and not view["can_dispatch"]
    assert view["owner"] == "unknown" and not view["due"]
    with pytest.raises(HubStoreError):
        sources.flag(pin, item["quote"])
    sync(board, restart=True, limit=1)
    assert sources.search("海报")["items"][0]["tasks"] == [result["id"]]
    board.mutate(result["id"], Mutation(op="ignore", version=board.detail(result["id"])["version"]))
    assert not sources.search("海报")["items"][0]["quote"]
    with pytest.raises(HubStoreError):
        sources.flag(pin, item["quote"])
    lead = sources.search("偏红")["items"][0]
    n = len(board.file.read().tasks)
    assert lead["reuse"]
    existing = sources.flag(Pin(**lead["pin"]), lead["quote"])
    assert len(board.file.read().tasks) == n
    assert board.detail(existing["id"])["status"] == "verify"
    board.hub.update_raw_privacy(raw, "local_only")
    assert not sources.search("海报")["items"]
    for nearby in (True, False):
        with pytest.raises(HubStoreError):
            sources.inspect(pin, nearby=nearby)
    with pytest.raises(HubStoreError):
        sources.flag(pin, item["quote"])


def test_source_lookup_does_not_quote_a_different_fragment_or_reveal_missing_blob(board):
    from context_hub.todo_sources import Sources

    put(board, 1, "b" * 33000 + " tailmatch 之后")
    sync(board)
    lookup = Sources(board)
    result = lookup.search("tailmatch")
    item = result["items"][0]
    assert item["offset"] > 32000 and "tailmatch" in item["excerpt"] and not item["quote"]
    blob = next((board.hub.data_dir / "blobs").rglob("*.txt"))
    blob.write_text("tampered tailmatch")
    page = lookup.search("tailmatch")
    assert page["unreadable"] == 1 and page["items"] == []


@pytest.mark.parametrize("limit", [1, 250])
@pytest.mark.parametrize("restart", [True, False])
def test_changed_answer_rechecks_same_pair_without_a_phantom_withdrawal(board, restart, limit):
    ask = put(board, 1, "PINE-70 请你写一篇短文。")
    reply = put(board, 2, "我正在起草初版。", role="assistant")
    (first,) = sync(board)
    old_stamp = pin(board, reply)["stamp"]
    assert first["evidence_count"] == 2
    assert put(board, 2, "我已完成第二版，请你核对。", role="assistant") == reply
    assert pin(board, reply)["stamp"] != old_stamp
    assert board.detail(first["id"])["unavailable"]
    (after,) = sync(board, limit=limit, restart=restart)
    assert after["id"] == first["id"] and not after["unavailable"]
    assert after["status"] == "verify" and not after["can_dispatch"]
    evidence = board.detail(first["id"])["evidence"][0]
    assert evidence["id"] == ask
    assert evidence["related"][0] == {**pin(board, reply), "contradicts": False}
    assert "第二版" in evidence["response"]["quote"]
    assert sync(board, restart=True) == [after]


@pytest.mark.parametrize("changed", ["prompt", "reply", "report"])
def test_revoked_single_lead_never_promotes_to_an_empty_task(board, changed):
    from context_hub.todo_review import Review

    if changed == "report":
        target = put(board, 4, "PINE-92 已交付灯光清单。", role="assistant")
    else:
        ask = put(board, 1, "灯光应该怎么安排？")
        answer = put(board, 2, "先试一下暖色。", role="assistant")
        target = ask if changed == "prompt" else answer
    assert sync(board) == []
    review = Review(board)
    (lead,) = review.page()["items"]
    board.hub.update_raw_privacy(target, "local_only")
    assert board.listing(history=True)["items"] == []
    assert sync(board) == []
    assert sync(board, restart=True, limit=1) == []
    with pytest.raises(HubStoreError):
        review.flag(lead["key"], lead["text"])
    assert "暖色" not in json.dumps(review.page(), ensure_ascii=False)


def test_revised_question_stays_in_review_until_the_owner_promotes_it(board):
    from context_hub.todo_review import Review

    put(board, 1, "灯光应该怎么安排？")
    put(board, 2, "先试一下暖色。", role="assistant")
    assert sync(board) == []
    review = Review(board)
    (lead,) = review.page()["items"]
    put(board, 2, "建议现在用冷色。", role="assistant")
    assert not board.listing()["items"]
    assert sync(board, restart=True) == []
    (fresh,) = review.page()["items"]
    assert fresh["key"] != lead["key"] and "冷色" in fresh["answer"]
    with pytest.raises(HubStoreError):
        review.flag(lead["key"], lead["text"])
    added = review.flag(fresh["key"], fresh["text"])
    board.hub.update_raw_privacy("ev_note2", "local_only")
    (visible,) = sync(board)
    assert visible["id"] == added["id"]
    assert visible["unavailable"] and not visible["can_dispatch"]
    assert visible["status"] == "verify"

@pytest.mark.parametrize("statement", [
    "算了不用整理了，取消这项安排。", "取消这项任务。", "这项安排取消了。",
    "Cancel this task.", "Cancel the assignment.",
])
def test_owner_cancels_anchored_task_across_sessions(board, statement):
    put(board, 1, "FERN-63 请你周三前整理展品清单。")
    (initial,) = sync(board)
    assert initial["can_dispatch"]
    put(board, 2, "FERN-63 " + statement, session="correction")
    (item,) = sync(board, limit=1)
    assert item["status"] == "cancelled" and item["id"] == initial["id"]
    assert item["evidence_count"] == 2 and not item["can_dispatch"] and not item["due"]
    assert not board.listing()["items"]


@pytest.mark.parametrize("statement", [
    "等馆方审批下来后再布展。", "等印厂签字后再交稿。", "Waiting on a new approval.",
    "先不用发，我还没决定。", "Please hold off for now.", "Don't send it yet.",
])
def test_owner_wait_removes_old_deadline_without_assigning_new_work(board, statement):
    put(board, 1, "IRIS-551 请你周三前整理器材清单。")
    put(board, 2, "IRIS-551 " + statement, session="later")
    (item,) = sync(board, limit=1)
    assert item["status"] == "waiting" and not item["due"] and not item["can_dispatch"]
    assert item["trigger"] and item["evidence_count"] == 2


@pytest.mark.parametrize("statement", [
    "不要取消这项任务。", "如果取消这项安排会怎样？", "Do not cancel this task.",
    "The quote was “Cancel this task.”", "No longer waiting on the client.",
    "The team is waiting on a different approval.", "If we are waiting on a permit, is that ok?",
    "对方说：等印厂签字后再交稿。", "请不要等印厂签字后再交稿。", "先不用取消这项安排。",
    "I finished only the outline.", "Can we cancel this task?", "Hold off on cancelling anything.",
])
def test_conflicting_words_are_not_owner_closure_or_wait(board, statement):
    put(board, 1, "IRIS-75 我负责核对设备。")
    put(board, 2, "IRIS-75 " + statement, session="remark")
    assert all(row["status"] not in ("waiting", "cancelled", "done") for row in sync(board))


def test_partial_cancellation_does_not_close_or_dispatch_the_whole_ticket(board):
    put(board, 1, "HAZE-215 请你整理展览的灯光和背景方案。")
    put(board, 2, "HAZE-215 只取消灯光，背景照旧。", session="amendment")
    (item,) = sync(board)
    assert item["status"] == "verify" and not item["can_dispatch"]
    assert item["evidence_count"] == 2


def test_clear_cancel_does_not_cross_projects_or_let_assistant_close(board):
    put(board, 1, "HAZE-137 请你整理展品清单。")
    put(board, 2, "HAZE-137 取消这项任务。", session="different", project="willow")
    put(board, 3, "HAZE-137 Cancel this task.", role="assistant")
    (item,) = [c for c in sync(board) if c["project"] == "ginkgo"]
    assert item["status"] not in ("cancelled", "done")
    assert all(q["session_id"] != "different" for q in board.detail(item["id"])["evidence"])


def test_declining_an_assistant_offer_does_not_create_work(board):
    put(board, 1, "LAGOON-16 要我代发邀请吗？", role="assistant")
    put(board, 2, "LAGOON-16 先不用发，我还没决定。")
    assert not sync(board)
    # A late backfill can still match a real earlier request, keeping it on hold.
    put(board, 0, "LAGOON-16 请你周四发出邀请。", session="original")
    (item,) = sync(board)
    assert item["status"] == "waiting" and not item["can_dispatch"] and not item["due"]

@pytest.mark.parametrize("message", [
    "移动展台的计划整个取消，不再安排了。",
    "换门牌的工作直接取消，其余不变。",
    "Let's call off this job for now.",
    "I'm cancelling the booth assembly.",
    "停一下，先不要执行这项安排。",
    "Hold off on sending the announcement.",
])
def test_owner_cross_channel_withdrawal_freezes_old_assignment(board, message):
    put(board, 1, "ROWAN-83 请你周五前准备展览计划。")
    assert sync(board)[0]["can_dispatch"]
    put(board, 2, "ROWAN-83 " + message, source="mail.sample", kind="message", session="sent")
    (card,) = sync(board)
    assert card["status"] in {"waiting", "verify", "cancelled"}
    assert not card["can_dispatch"] and not card["due"]


def test_ticketed_correction_flags_its_calendar_event_but_not_another_appointment(board):
    start = now_ms() + 7200000
    for i, title in enumerate(("ALDER-11 植树活动", "ALDER-12 植树活动"), 1):
        put(board, i, title, source="calendar.local", kind="calendar_event", ts=start + 1000 * i,
            info={"state": "confirmed"}, actor="owner")
    put(board, 3, "ALDER-11 整项取消，改日另行通知。", session="correction")
    cards = sync(board, limit=1)
    calendar = {c["title"]: c for c in cards if c["title"].endswith("植树活动")}
    assert calendar["ALDER-11 植树活动"]["status"] == "verify"
    assert calendar["ALDER-11 植树活动"]["conflicts"]
    assert not calendar["ALDER-11 植树活动"]["due_ms"]
    assert calendar["ALDER-12 植树活动"]["status"] == "self"
    assert not calendar["ALDER-12 植树活动"]["conflicts"]


@pytest.mark.parametrize("sentence", [
    "Holding until the team confirms the new window.",
    "Blocked until the carpenter checks the floor.",
    "I need to order the seats, but I am waiting on the new design.",
    "目前只能等场馆批准才能开工。", "得等师傅把工具送到以后才能开始。",
])
def test_dependency_is_a_wait_not_an_assignment(board, sentence):
    put(board, 1, "GRASS-162 我会周三发出安排。")
    put(board, 2, "GRASS-162 " + sentence, session="handover")
    (card,) = sync(board)
    assert card["status"] == "waiting" and not card["can_dispatch"]
    assert card["trigger"] and not card["due"]


@pytest.mark.parametrize("statement", [
    "先不用你整理了。", "不用帮我安排布展。", "请你不要再帮我写这封信。",
    "不需要你帮我确认。", "先别帮我提交。", "请先暂停这项任务。",
    "Please do not send the plan.", "Please don't schedule anything.",
    "Please stop preparing the catalog.", "Pause this assignment for now.",
    "Actually, please hold off for now.", "Never mind, skip this.", "先暂停，我还没想好。",
    "不用麻烦你了，先别动排版。", "请你先别修改布展方案。",
])
def test_refusal_of_help_never_becomes_a_request_or_a_cancellation(board, statement):
    put(board, 2, "RIVER-37 " + statement, session="later")
    assert not sync(board)
    put(board, 1, "RIVER-37 请你周五交付布展计划。", session="original")
    (card,) = sync(board, limit=1)
    assert card["status"] == "waiting" and not card["can_dispatch"] and not card["due"]
    assert card["evidence_count"] == 2 and card["trigger"] and card["trigger"] in ("RIVER-37 " + statement)


@pytest.mark.parametrize("statement", [
    "不用帮我安排，下班后我自己去库房检查灯架。",
    "先不用你整理，明天上午我自己核对借用记录。",
    "Please don't arrange it, I'll handle it myself.",
    "这个我自己处理。", "这件事我自己来，不用你负责了。", "I'm taking this over myself.",
])
def test_explicit_takeover_is_personal_and_prior_assignment_needs_review(board, statement):
    put(board, 2, "RIVER-38 " + statement, session="owner")
    (card,) = sync(board)
    assert card["status"] == "self" and not card["can_dispatch"]
    put(board, 1, "RIVER-38 请你周五前整理记录。", session="other")
    (current,) = sync(board, limit=1)
    assert current["status"] == "verify" and current["owner"] == "self"
    assert current["id"] == card["id"] and statement in current["next_step"]
    assert not current["can_dispatch"] and not current["due"]
    assert sync(board, restart=True)[0]["id"] == current["id"]


@pytest.mark.parametrize("statement", [
    "Pause the catalog print run until the editor has signed the proof.",
    "Please pause work until we have the new measurements.",
    "Please hold the order until the hall reopens.",
])
def test_pause_until_preserves_the_trigger_and_suppresses_the_original_date(board, statement):
    put(board, 1, "RIVER-39 请你周五前交付样稿。")
    put(board, 2, "RIVER-39 " + statement, session="later")
    (task,) = sync(board)
    assert task["status"] == "waiting" and "until" in task["trigger"]
    assert task["evidence_count"] == 2 and not task["due"] and not task["can_dispatch"]


@pytest.mark.parametrize("statement", [
    "不用帮我安排。", "不用你整理，我自己去核对。", "Please don't send it.",
    "Please pause the order until the hall reopens.", "先等一下。", "先暂停", "不用了。",
    "先不用发，我还没决定。", "我自己来做。", "Hold off for now.",
])
def test_unticketed_refusal_suspends_the_previous_ask_in_the_same_thread(board, statement):
    put(board, 1, "请你周三前整理画展邀请函。")
    assert sync(board)[0]["can_dispatch"]
    put(board, 2, statement)
    (task,) = sync(board, limit=1)
    assert not task["can_dispatch"] and not task["due"]
    assert task["status"] in {"waiting", "verify"} and task["evidence_count"] == 2


@pytest.mark.parametrize("statement", [
    "不用着急，请你帮我整理两套展架。", "Please arrange a pause in the tour for lunch.",
    "Please schedule the next inspection.", "请你帮我确认收到的展品。",
])
def test_legitimate_requests_still_reach_the_owner_review_flow(board, statement):
    put(board, 1, "RIVER-40 " + statement)
    (task,) = sync(board)
    assert task["status"] == "agent" and task["can_dispatch"]


def test_only_current_author_changes_replace_the_display_heading(board):
    put(board, 1, "POND-87 请你拟三个展板标题。")
    put(board, 2, "POND-87 只保留第二条，改为一般疑问句。", session="b")
    card, = sync(board)
    assert card["show_revision"] and card["status"] == "agent"
    assert card["title"] == "POND-87 请你拟三个展板标题。"
    assert "只保留第二条" in card["next_step"]
    assert board.detail(card["id"])["show_revision"]
    act(board, card, "edit", edits={"title": "新版展板"})
    edited, = board.listing()["items"]
    assert edited["title"] == "新版展板" and not edited["show_revision"]
    board.hub.update_raw_privacy("ev_note2", "local_only")
    missing, = board.listing()["items"]
    assert missing["unavailable"] and not missing["show_revision"]


def test_waiting_change_cannot_promote_an_assistant_or_overwrite_a_correction(board):
    put(board, 1, "OAK-25 我来提交校样。")
    put(board, 2, "OAK-25 改为等新版样书。", session="b")
    card, = sync(board)
    assert card["status"] == "waiting" and card["show_revision"]
    act(board, card, "edit", edits={"next_step": "需要核对细节"})
    edited, = board.listing()["items"]
    assert not edited["show_revision"]
    put(board, 3, "OAK-25 改为直接发送。", session="b", role="assistant")
    after, = sync(board)
    assert not after["show_revision"] and "直接发送" not in after["next_step"]


def test_quote_alone_cannot_become_a_task_via_assistant_reply(board):
    put(board, 1, "> 收到。我来提交样稿。")
    put(board, 2, "需要你确认内容。", role="assistant")
    assert not sync(board)


def test_quoted_ticket_cannot_capture_an_unrelated_owner_promise(board):
    put(board, 1, "KITE-41 我来提交样稿。")
    put(board, 2, "> KITE-41 收到。\n我来整理纸鸢的最终稿。", session="other")
    assert len(sync(board)) == 2


def test_inline_ticket_still_links_to_the_owner_correction(board):
    put(board, 1, "请你帮我整理 `KITE-42` 的校样。")
    put(board, 2, "KITE-42 取消。", session="other")
    (task,) = sync(board)
    assert task["status"] == "cancelled"


def test_explicit_case_variant_reschedule_updates_its_own_ticket(board):
    put(board, 1, "FERN-32 帮我安排布展。")
    put(board, 2, "fern-32 改成周五交付。", session="other")
    (task,) = sync(board)
    assert task["status"] not in ("done", "cancelled")


def test_reclassify_only_untouched_false_promises_on_inventory_upgrade(board, monkeypatch):
    import re

    from context_hub import todo_inventory, todo_signals

    put(board, 1, "我来自杭州。")
    put(board, 2, "我来自上海。")
    with monkeypatch.context() as old:
        old.setattr(todo_inventory, "SIGNAL_VIEW", "legacy-signal")
        old.setattr(todo_signals, "_PERSONAL", re.compile("我来"))
        before = {item["title"]: item for item in sync(board)}
        assert len(before) == 2
        ignored = before["我来自上海。"]
        act(board, ignored, "ignore")
    assert board.scan()["reset"]
    sync(board, limit=1)
    assert not board.listing()["items"]
    assert board.detail(ignored["id"])["status"] == "ignored"
    assert board.detail(before["我来自杭州。"]["id"])["status"] == "signal"
    assert not board.detail(before["我来自杭州。"]["id"])["can_dispatch"]


def test_today_tasks_are_scoped_read_only_and_revalidated(board, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from context_eval import workbench_todos

    put(board, 1, "我会提交分组名单。")
    put(board, 2, "我会去现场安排。", session="b", project="demo-two")
    put(board, 3, "请你整理原始材料。", session="c")
    items = sync(board)
    task = next(v for v in items if v["owner"] == "self" and v["project"] == "ginkgo")
    handoff = workbench_todos.service(board.hub)
    monkeypatch.setattr(handoff, "recover", lambda: pytest.fail("unexpected recovery"))
    app = FastAPI()
    app.include_router(workbench_todos.build_todo_router(handoff))
    path = "/api/todos/day"
    original = board.file.path.read_bytes()
    with TestClient(app, base_url="http://localhost") as client:
        assert client.get(path).status_code == 403
        client.headers.update({"Origin": "http://localhost", "X-Raw-Memory-Workbench": "todos"})
        result = client.get(path)
        assert result.headers["cache-control"] == "no-store"
        assert len(result.json()["items"]) == 2
        assert client.get(path + "?project=ginkgo").status_code == 422
        scoped = client.post(path, json={"project": "ginkgo"}).json()
        (only,) = scoped["items"]
        assert only["id"] == task["id"]
        assert not {"evidence", "acceptance", "targets", "deliverable"} & only.keys()
        assert board.file.path.read_bytes() == original
        act(board, task, "done")
        assert not client.post(path, json={"project": "ginkgo"}).json()["items"]
        monkeypatch.setattr(workbench_todos, "paused", lambda root: True)
        assert client.get(path).json() == {"paused": True, "items": []}
