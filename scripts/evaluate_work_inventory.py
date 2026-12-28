"""Deterministic component audit. No installed store, CLI, network or Memory input.

Each expected item identifies specific source rows, current status, deadline and
(optional) waiting condition. Assignment to a category is fixed before replay.
Zero expected items = a negative control. See docs/context-workbench.md.
"""

from __future__ import annotations

import json
import tempfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from context_hub.models import now_ms
from context_hub.store import HubStore
from context_hub.todo_board import TodoBoard


# A user in A/B, reply in a/b, I issue, M incoming message, S outgoing,
# K calendar, U automation. Session labels and all contents are fictional.
class Expected(NamedTuple):
    rows: tuple[int, ...]
    status: str
    due: str = ""
    condition: str = ""
    owner: str = ""
    category: str = ""


@dataclass(frozen=True)
class Case:
    category: str
    key: str
    inputs: tuple[str, ...]
    expected: tuple[Expected, ...] = ()
    hidden: tuple[int, ...] = ()


P, T, R, C = "commitment", "project", "recurring", "change"
CASES = (
    Case(
        P, "meeting", ("S 我们约好周四下午三点碰面。",), (Expected((0,), "self", "周四下午三点"),)
    ),
    Case(P, "own", ("A 我负责把书签样张送去装订。",), (Expected((0,), "self"),)),
    Case(P, "date", ("S 明天下午两点见，已经约好了。",), (Expected((0,), "self", "明天下午两点"),)),
    Case(P, "calendar", ("K 陶艺课",), (Expected((0,), "self"),)),
    Case(P, "english", ("S I'll send the proof tomorrow.",), (Expected((0,), "self", "tomorrow"),)),
    Case(P, "another", ("M 我会周二发来样书。",), (Expected((0,), "verify", owner="unknown"),)),
    # A matching prefix inside a longer expression does not establish an action.
    Case(P, "origin", ("A 我来自杭州。",)),
    Case(P, "past-visit", ("S 我来过这里。",)),
    Case(P, "reported-visit", ("M 我来过那里。",)),
    Case(P, "role-description", ("A 我负责的部门叫印务部。",)),
    Case(P, "study", ("A 我会计专业毕业。",)),
    Case(P, "past-meeting", ("S 昨天我会见了客户。",)),
    Case(T, "origin-question", ("A 你来自哪里？",)),
    Case(T, "visit-question", ("A 你来过这里吗？",)),
    Case(P, "review-proof", ("A 我来过目这份校样。",), (Expected((0,), "self"),)),
    Case(P, "calculate", ("S 我会计算装订成本。",), (Expected((0,), "self"),)),
    Case(P, "origin-and-task", ("A 我来自杭州，我会提交校样。",), (Expected((0,), "self"),)),
    Case(T, "filter", ("A 你来过滤重复的记录。",), (Expected((0,), "agent"),)),
    Case(P, "ability", ("A 我会游泳。",)),
    Case(P, "language", ("A 我会说两种语言。",)),
    Case(P, "ability-list", ("A 我会画画、弹琴，还会摄影。",)),
    Case(P, "habit", ("A 我会经常忘记带钥匙。",)),
    Case(P, "fiction", ("A I can swim.",)),
    Case(P, "concrete", ("S 我会画一张海报。",), (Expected((0,), "self"),)),
    Case(P, "ability-and-plan", ("A 我会游泳，我会提交分组名单。",), (Expected((0,), "self"),)),
    Case(T, "ability-and-request", ("A 我会游泳，请你整理分组名单。",), (Expected((0,), "agent"),)),
    Case(T, "status-only", ("A WAVE-11 有进展吗？",)),
    Case(T, "two-threads", ("A WAVE-12 请你修复目录。", "B WAVE-12 请你修复目录。",
                            "I WAVE-12 请你修复目录。"), (Expected((0, 1, 2), "agent"),)),
    Case(R, "two-tickets", ("A WAVE-13 为什么不见了？", "B WAVE-14 为什么不见了？")),
    Case(R, "revisit", ("A WAVE-15 为什么还没同步？", "B WAVE-15 为什么还没同步？"),
         (Expected((0, 1), "verify"),)),
    Case(C, "move", ("A WAVE-16 我来周五提交海报。", "B WAVE-16 改到周二。"),
         (Expected((0, 1), "self", "周二"),)),
    Case(C, "absent-owner", ("a WAVE-17 我已提交全部材料。",)),
    Case(P, "shortlist", ("M 初筛通过，面试另行通知。",)),
    Case(P, "invite", ("M 周二一起吃饭吗？",)),
    Case(P, "expiry", ("M 画稿下载链接周五到期，请及时处理。",)),
    Case(P, "hypothetical", ("A 假设我明天出发，需要准备什么？",)),
    Case(P, "machine", ("U 我会明天上传票据。",)),
    Case(P, "quote", ("A 这段原话是「我负责周五交付」。",)),
    Case(
        T,
        "reviewer",
        ("A 松林画册先推进。", "a 草稿已完成，还需要你确认封面颜色。"),
        (Expected((0, 1), "verify"),),
    ),
    Case(
        T,
        "sync",
        (
            "A OAK-21 请你整理画册大纲。",
            "B OAK-21 请你整理画册大纲。",
            "I OAK-21 请你整理画册大纲。",
        ),
        (Expected((0, 1, 2), "agent"),),
    ),
    Case(
        T,
        "waiting",
        ("A OAK-22 我来周五提交校样。", "B OAK-22 改为等新版样书。"),
        (Expected((0, 1), "waiting", condition="等新版"),),
    ),
    Case(
        T,
        "condition",
        ("A OAK-23 先等对方确认纸张。",),
        (Expected((0,), "waiting", condition="等对方"),),
    ),
    Case(T, "decision", ("A OAK-24 需要我拍板版式。",), (Expected((0,), "self"),)),
    Case(
        T,
        "separate",
        ("A OAK-25 请你做 Web 版本。", "B OAK-25 请你做原生版本。", "a OAK-25 Web 已交付。"),
        (Expected((0, 2), "reported"), Expected((1,), "agent")),
    ),
    Case(T, "simple", ("A OAK-26 帮我生成一份检查清单。",), (Expected((0,), "agent"),)),
    Case(T, "suggestion", ("a 我建议你明天提交海报。",)),
    Case(T, "conditional", ("A 如果需要，请你再联络编辑。",)),
    Case(T, "denied", ("A 我没有答应周二提交。",)),
    Case(T, "hidden", ("A OAK-28 请你把画册发给印厂。",), hidden=(0,)),
    Case(
        R,
        "repeat",
        ("A 排版为什么还会溢出？", "B 排版为什么还会溢出？"),
        (Expected((0, 1), "verify"),),
    ),
    Case(
        R,
        "explicit-id",
        ("A OAK-31 进度怎么样了？", "B OAK-31 为什么还没解决？"),
        (Expected((0, 1), "verify"),),
    ),
    Case(R, "single", ("A OAK-32 进度怎么样了？",)),
    Case(
        R,
        "resolved",
        ("A OAK-33 为什么丢行距？", "B OAK-33 为什么丢行距？", "B OAK-33 我已经完成验收。"),
        (Expected((0, 1, 2), "done"),),
    ),
    Case(
        R,
        "same-thread",
        ("A OAK-35 怎么还是空白？", "A OAK-35 怎么还是空白？"),
        (Expected((0, 1), "verify"),),
    ),
    Case(
        R,
        "unrelated",
        (
            "A 纸张为什么发黄？",
            "B 木板为什么发白？",
        ),
    ),
    Case(
        C,
        "reschedule",
        ("A OAK-41 我周五交版。", "B OAK-41 改到下周一上午十点。"),
        (Expected((0, 1), "self", "下周一上午十点"),),
    ),
    Case(
        C,
        "cancelled",
        (
            "A OAK-42 请你周五发布草稿。",
            "B OAK-42 取消发布。",
            "a OAK-42 已完成发布。",
            "B OAK-42 请你周五发布草稿。",
        ),
        (Expected((0, 1, 2, 3), "cancelled"),),
    ),
    Case(
        C,
        "approved",
        ("A OAK-43 我来做最终核对。", "B OAK-43 我已完成核对。"),
        (Expected((0, 1), "done"),),
    ),
    Case(
        C,
        "delivery",
        ("A OAK-44 请你制作展签。", "a 已完成展签，附上第一版。"),
        (Expected((0, 1), "reported"),),
    ),
    Case(
        C,
        "changed",
        ("A OAK-45 请你写三条标题。", "a Pine / Moss / Oak", "B OAK-45 只保留第二条，改成问句。"),
        (Expected((0, 1, 2), "agent"),),
    ),
    Case(
        C,
        "no-cancel",
        ("A OAK-46 请你制作海报。", "B OAK-46 不要取消发布。"),
        (Expected((0,), "agent", category=T),),
    ),
    Case(
        C,
        "conditional-close",
        ("A OAK-47 我来提交展签。", "B OAK-47 等我确认完成后再说。"),
        (Expected((0, 1), "waiting", condition="等我"),),
    ),
    Case(C, "claimed", ("a OAK-48 我已经完成发布。",)),
)


def event(case: Case, idx: int, base: int) -> dict:
    role, text = case.inputs[idx].split(" ", 1)
    channel = {
        "I": "tasks.local",
        "M": "mail.sample",
        "S": "mail.sample",
        "K": "calendar.local",
    }.get(role, "ai_chat")
    sid = case.key + "-" + role.casefold()
    rid = f"ev_demo_{case.key}_{idx}"
    agent = role in {"a", "b"}
    user = role not in {"M", "I", "U"} and not agent
    return dict(
        id=rid,
        source=channel,
        kind={"I": "issue", "M": "message", "S": "message", "K": "event"}.get(role, "chat_turn"),
        t_start=base + idx * 500,
        actor="self" if user else "assistant" if agent else "sample",
        project="book-fair",
        device_id="local",
        context={
            "session_id": sid,
            "provider": "fixture",
            "cwd": "/fixture/art",
            "role": "assistant" if agent else "user" if user or role == "U" else "other",
            "turn_index": idx,
            "origin": "automation" if role == "U" else "user",
        },
        content={"text": text, "title": "Studio"},
        privacy={"tier": "local_only" if idx in case.hidden else "shareable"},
        provenance={
            "connector": "chat-history/fixture" if channel == "ai_chat" else "demo",
            "source_id": sid + ":" + str(idx),
        },
    )


def score(case: Case, cards: list[tuple[set[int], dict]]) -> tuple[Counter, list[str]]:
    stats = Counter(truth=len(case.expected), cases=1, withheld=len(case.hidden))
    issues = []
    groups = [set(g.rows) for g in case.expected]
    duplicate = set()
    used = set()
    for pins, card in cards:
        if pins.intersection(case.hidden):
            stats["leak"] += 1
            issues.append("restricted")
        if sum(bool(pins & group) for group in groups) > 1:
            stats["false_merge"] += 1
            issues.append("merged")
        if card["status"] in {"done", "cancelled"} and not any(
            pins & set(g.rows) and card["status"] == g.status for g in case.expected
        ):
            stats["false_close"] += 1
            issues.append("closed")
        key = tuple(sorted(pins))
        if key in duplicate:
            stats["duplicate"] += 1
        duplicate.add(key)
    for expected in case.expected:
        candidates = [
            (j, card)
            for j, (refs, card) in enumerate(cards)
            if set(expected.rows) <= refs and j not in used
        ]
        if not candidates:
            stats["miss"] += 1
            issues.append("missing")
            continue
        j, card = candidates[0]
        used.add(j)
        if (expected.status in {"waiting", "cancelled", "done"} and card["due"]) or (
            expected.status in {"cancelled", "done"} and card["status"] not in {"cancelled", "done"}
        ):
            stats["revived"] += 1
            issues.append("revived")
        if (
            card["status"] != expected.status
            or card["due"] != expected.due
            or expected.condition not in card["trigger"]
            or (expected.owner and expected.owner != card["owner"])
        ):
            stats["wrong_state"] += 1
            issues.append("state-" + card["status"] + "-" + card["owner"])
        elif (expected.category or case.category) not in card["kinds"]:
            stats["wrong_kind"] += 1
            issues.append("category-" + "-".join(card["kinds"]))
        else:
            stats["hit"] += 1
    stats["false_positive"] += len(cards) - len(used)
    if len(cards) > len(used):
        issues.append("extra")
    return stats, issues


def run(path: Path, *, page_size: int = 23, reverse: bool = False) -> dict:
    hub = HubStore(path)
    todo = TodoBoard(hub)
    by_id = {}
    base = now_ms() - 4_000_000
    cases = list(enumerate(CASES))
    with hub.batch_write():
        for i, c in reversed(cases) if reverse else cases:
            indices = list(range(len(c.inputs)))
            for j in reversed(indices) if reverse else indices:
                record = event(c, j, base + 10000 * i)
                by_id[record["id"]] = (c.key, j)
                hub.ingest_event(record)
    # Drain both initial and catch-up pages. A replay should not create tasks.
    while todo.scan(limit=page_size, pages=2)["more"]:
        pass
    snapshot = todo.listing(history=True)
    keys = [(v["id"], v["version"]) for v in snapshot["items"]]
    assert not todo.scan()["more"]
    assert keys == [(v["id"], v["version"]) for v in todo.listing(history=True)["items"]]
    board = todo.file.read()
    grouped = {c.key: [] for c in CASES}
    for item in snapshot["items"]:
        refs = {by_id[pin] for pin in board.tasks[item["id"]].pins()}
        assert len({k for k, _ in refs}) == 1, "Independent cases merged"
        key = next(iter(refs))[0]
        grouped[key].append(({i for _, i in refs}, item))
    rows = {
        k: Counter(
            {
                col: 0
                for col in (
                    "cases",
                    "truth",
                    "hit",
                    "miss",
                    "false_positive",
                    "wrong_state",
                    "wrong_kind",
                    "false_merge",
                    "duplicate",
                    "revived",
                    "false_close",
                    "leak",
                    "withheld",
                )
            }
        )
        for k in (P, T, R, C)
    }
    issues = {}
    for case in CASES:
        row, notes = score(case, grouped[case.key])
        rows[case.category].update(row)
        if notes:
            issues[case.key] = notes
    hub.close()
    # Always include the empty groups so a clean run can be distinguished
    # from a skipped category. Keep this report free of raw text.
    errors = {
        category: {
            "missed": [c.key for c in CASES if c.category == category and "missing" in issues.get(c.key, ())],
            "extra": [c.key for c in CASES if c.category == category and "extra" in issues.get(c.key, ())],
        }
        for category in rows
    }
    return {"counts": rows, "issues": issues, "errors_by_signal": errors, "scanned": snapshot["processed"]}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as path:
        print(json.dumps(run(Path(path)), indent=2, ensure_ascii=False))
