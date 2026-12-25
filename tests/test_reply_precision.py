"""Only current, authored requests belong in a project's review queue."""

from contextlib import closing

import pytest

from context_hub.models import now_ms
from context_hub.store import HubStore
from context_hub.todo_attention import recent_reviews
from context_hub.todo_board import TodoBoard
from context_hub.todo_replies import reply_reason

_NON_REQUESTS = [
    "示例 v2.1 请你确认明细。",
    "上次 v2.3.7 上线时已完成测试。",
    "不是说 book.js 已经提交。",
    "If notes.md is absent, please confirm the branch.",
    "If .env is missing, please confirm the target.",
    "If print.sh fails, I cannot proceed.",
    "Example: e.g. please confirm the target.",
    "e.g. please confirm the color.",
    "原文是“早上好，\n请你确认纸张。\n再见”。",
    'The email reads "Hello,\r\nPlease approve the offer.\r\nThanks".',
    "The note says 'I can't attend. Please confirm the venue.'",
    "The email reads 'I'm away.\nPlease confirm the date.'",
    "The note reads ‘We don’t know.\nPlease confirm the version.’",
    "The log shows v2's message: 'Please confirm the target.'",
    'Tested on 14" monitor.\n> Note": Please approve the offer.',
    'Tested on 14" monitor:\n```python\nmsg = """\nPlease approve the deployment.\n"""\n```\n',
    'Unclosed "label\n~~~txt\n": Please confirm the target.\n~~~',
    'Unclosed "label\n> Note": Please approve the proof.',
    'The note says "Hi,\n\n> Sample": Please approve it.\nPlease confirm the date.\nThanks."',
    '原文“开始\n```text\n”请确认字号。\n```\n请你审批纸张。\n结束”。',
    "原文是“他说“你好”，\n请你确认旧稿。\n再见”。",
    "消息「收悉\n他说「你好」\n请你审批旧稿。\n谢谢」",
    "记录『他说『明天』，\n已完成测试。\n结束』",
    "收到消息「大家好\n目前无法继续。\n请知悉」",
    "Here is the log: `start\nJob completed.\nend`",
    "请你确认封面。现已解决，不需要你确认了。",
    "请你审批样稿。\n无需审批了。",
    "Please confirm the colors. Resolved — no need for your confirmation.",
    "Please approve the proof. We no longer need your approval.",
]


@pytest.mark.parametrize("text", _NON_REQUESTS)
def test_non_requests_are_not_promoted(text):
    assert reply_reason(text) == ("response", 0)


@pytest.mark.parametrize(("prefix", "live", "suffix"), [
    ("示例 v2.0 请你确认目录。", "请确认封面。", ""),
    ("If notes.md is missing, please wait. ", "Please confirm the branch.", ""),
    ("原文是“开始\n请你确认旧版本。\n结束”。", "请你确认新版。", ""),
    ('The note says "Hello,\r\nPlease confirm the first draft.\r\nThanks". ', "Please approve it.", ""),
    ("Check v2's output.\n", "Please confirm the version.", ""),
    ('Tested on 14" monitor.\n', "Please confirm the layout.", ""),
    ("The stand is 5' 10\".\n", "Please approve the size.", ""),
    ("A poster from the '90s.\n", "Please confirm the print run.", ""),
    ('Draft "label\n> Note": Please confirm the draft.\n', "Please approve the final.", ""),
    ('The note said "Please confirm page 14". ', "Please approve the final.", ""),
    ('The note says "Hi,\n\n> Note": text\nPlease confirm the date.\nThanks." ', "Please approve it.", ""),
    ("The email says 'I'm away.\nPlease confirm the date.' ", "Please approve the proof.", ""),
    ("原文是“他说“你好””。", "请你确认新版。", ""),
    ("", "请你确认新版。", "来信「说「已确认」」。"),
    ("原文‘他写‘内容’。\r\n请你审批旧稿。’\r\n", "请你确认新版。", ""),
    ("“" * 10_000 + "请你确认原稿。" + "”" * 10_000, "请你确认新版。", ""),
    ("请你确认旧稿。不用确认了。", "请确认新稿。", ""),
    ("", "请你确认目录。", "无需审批了。"),
    ("", "请你确认标题。", "印刷问题已解决。"),
    ("", "Please approve the proof.", " No need to confirm."),
    ("", "Please confirm the deadline.", ' The example says "No need to confirm."'),
    ('The note says "Correction,\nplease confirm the colors." ', "Please approve the proof.", ""),
    ("", "Please confirm the address.", " If resolved, no need to confirm."),
])
def test_live_request_keeps_its_literal_offset(prefix, live, suffix):
    assert reply_reason(prefix + live + suffix) == ("decision", len(prefix))


def test_project_reviews_cite_only_live_decisions(tmp_path):
    real = "请你确认新版封面。"
    text = "来信“您好\n请你确认旧稿。\n" + "原文。" * 100 + "\n谢谢”。" + real
    with closing(HubStore(tmp_path)) as hub:
        board = TodoBoard(hub)
        at = now_ms() - 3_600_000
        for index, reply in enumerate([text, *_NON_REQUESTS]):
            for role, body in [("user", f"BOOK-{index + 30} 请你准备画册。"), ("assistant", reply)]:
                key = f"{role}{index}"
                hub.ingest_event({
                    "id": f"ev_{key}", "source": "ai_chat", "kind": "chat_turn",
                    "project": "book", "actor": "self" if role == "user" else "helper",
                    "device_id": "test", "privacy": {"tier": "shareable"}, "t_start": at,
                    "valid_until": at + 86_400_000, "content": {"text": body},
                    "context": {"role": role, "session_id": f"s{index}", "cwd": "/sample/book",
                                "origin": "user"},
                    "provenance": {"connector": "chat-history/example", "source_id": key},
                })
                at += 1000
        while board.scan()["more"]:
            pass
        row, = recent_reviews(board, project="book", owner=True)["items"]
        assert row["reason"] == "decision" and row["request"]["id"] == "ev_user0"
        cited = row["reply"]
        assert cited["id"] == "ev_assistant0" and real in cited["quote"]
        assert cited["quote"] in board.stream.expand(cited["id"], stamp=cited["stamp"])["text"]
