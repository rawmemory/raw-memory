"""Status requests name a project and sometimes the desired *sources* of evidence."""

import pytest

from context_hub.mcp_server import execute_recall
from context_hub.models import RawEventIn, now_ms
from context_hub.overview_query import parse_overview
from context_hub.relations import recall_compact_relations
from context_hub.store import HubStore


@pytest.mark.parametrize("subject", ["VioletPier", "白帆计划", "Cobalt Valley"])
def test_project_overview_uses_titles_and_real_channels_before_budgeting(tmp_path, subject):
    store = HubStore(tmp_path)
    clock = now_ms() - 300_000

    def ingest(key, source, title, body, *, project="marine", tier="shareable"):
        record = RawEventIn(
            id=f"ev_overview_{key}",
            t_start=clock + key * 100,
            actor="self",
            source=source,
            kind="note",
            project=project,
            content={"title": title, "text": body},
            provenance={"connector": "fixture", "source_id": str(key)},
            privacy={"tier": tier, "locked": tier != "shareable"},
        )
        return store.ingest_event(record, sync_md=False)["event"]["id"]

    try:
        wanted = {
            ingest(1, "email.local", f"{subject} / samples", "The blue material arrived."),
            ingest(2, "calendar.local", f"{subject} / fitting", "Meet on Tuesday at noon."),
            ingest(3, "notes.obsidian", f"{subject} / review", "笔记已整理，等待签收。"),
        }
        fourth = ingest(4, "files.local", f"{subject} / index", "Item list ready.")
        ingest(5, "notes.obsidian", "Other news", "邮件、日历和笔记中的原始依据与项目进展")
        ingest(6, "email.local", f"{subject}Pro / sample", "Latest project progress")
        ingest(7, "notes.obsidian", f"{subject} / draft", "Hidden", tier="local_only")
        hidden = ingest(8, "calendar.local", f"{subject} / moved", "Removed")
        assert store.delete_raw(hidden)["deleted"]

        def ids(q, **kw):
            pack = store.get_context_pack(
                query=q, agent=True, record_usage=False, max_tokens=4000, **kw
            )
            return {r["id"] for r in pack["raw_evidence"]}

        question = f"{subject} 这个项目最近有什么进展？请给出邮件、日历和笔记中的原始依据。"
        assert ids(question) == wanted
        assert ids(f"What is the current status of {subject}?") == wanted | {fourth}
        assert ids(f"{subject} latest project progress") == wanted | {fourth}
        assert ids(f"{subject} 邮件 日历 笔记") == wanted
        assert ids(f"How is {subject} going? Cite emails, calendar and notes.") == wanted
        assert ids(f"{subject} 海底电缆 承载 测量") == set()
        assert ids(question, project="unrelated") == set()
        assert ids(question, project="marine") == wanted
        recalled = execute_recall(store, query=question, max_tokens=1800)
        assert {r["id"] for r in recalled["raw_evidence"]} == wanted
    finally:
        store.close()


@pytest.mark.parametrize(
    "query",
    [
        "CobaltPier 育苗 土温 肥料",
        "CobaltPier 海藻养殖最近有什么进展？",
        "What is the current status of CobaltPier and PearlBay?",
        "CobaltPier project progress without emails",
        "邮件和笔记的项目进展",
        "CobaltPier 邮件",
        "最新项目进度",
        "status of 2026",
    ],
)
def test_other_topics_are_not_overview_requests(query):
    result = parse_overview(query, ["CobaltPier / sample", "PearlBay / team"])
    assert result is None or result.topic


def test_literal_project_names_do_not_admit_noise_or_prefix_neighbors():
    rows = [
        {"id": "yes", "title": "DayPier / poll", "source": "notes.manual"},
        {"id": "prefix", "title": "DayPierWest", "source": "email.local"},
        {"id": "unrelated", "title": "邮件和笔记", "source": "email.local"},
        {"id": "noise", "title": "DayPier / visit", "source": "browser"},
        {"id": "tool", "title": "DayPier / trace", "source": "ai_chat"},
    ]
    result = HubStore._filter_raw_evidence_for_pack(
        rows,
        query="DayPier 这个项目最近有什么进展？",
        low_signal_raw_ids={"noise"},
        tool_trace_raw_ids={"tool"},
    )
    assert [row["id"] for row in result] == ["yes"]


@pytest.mark.parametrize(
    "name", ["栖潮", "文件管理系统", "Mail Caravan", "In-Memory", "Project-42"]
)
def test_status_then_followups_distinguish_whole_names_and_neighbours(name):
    labels = [name + "｜sample", name + "Plus｜sample"]
    for q in (
        f"{name}项目最近进展怎么样？票价、人数和彩排呢？",
        f"How is {name} coming along? How many tickets, and when is rehearsal?",
    ):
        intent = parse_overview(q, labels)
        assert intent and not intent.channels
        if intent.topic:
            assert intent.matches_field("票价待定") and not intent.matches_field("风车已安装")
        assert intent.matches_title(labels[0])
        assert not intent.matches_title(labels[1])


def test_retired_project_does_not_reintroduce_neighbour_in_recent_episodes(tmp_path):
    store = HubStore(tmp_path)
    try:
        for i, name in enumerate(("ArrowBay", "ArrowBayPlus")):
            store.ingest_event(
                RawEventIn(
                    id=f"ev_neighbor_{i}",
                    source="notes.obsidian",
                    kind="note",
                    t_start=now_ms() - 50_000 + i,
                    actor="self",
                    content={"title": f"{name} · update", "text": f"project progress {i}"},
                    provenance={"connector": "fixture", "source_id": str(i)},
                    privacy={"tier": "shareable"},
                ),
                sync_md=False,
            )
        assert store.delete_raw("ev_neighbor_0")["deleted"]
        pack = store.get_context_pack(query="ArrowBay latest project progress", max_tokens=4000)
        assert not pack["raw_evidence"]
        assert not pack["episodes"]
        assert "ArrowBayPlus" not in pack["rendered_markdown"]
    finally:
        store.close()


def test_coverage_cutoff_cannot_drop_a_named_source():
    rows = [
        {
            "id": "note",
            "source": "notes.obsidian",
            "title": "IronPier / review",
            "snippet": "IronPier progress emails calendars notes project status",
        },
        {
            "id": "mail",
            "source": "email.local",
            "title": "IronPier / material",
            "snippet": "Bought.",
        },
        {
            "id": "calendar",
            "source": "calendar.local",
            "title": "IronPier / talk",
            "snippet": "Friday.",
        },
    ]
    result = HubStore._filter_raw_evidence_for_pack(
        rows, query="IronPier project status, cite emails, calendars and notes"
    )
    assert {r["id"] for r in result} == {"mail", "calendar", "note"}


@pytest.mark.parametrize(
    "query",
    [
        "报销",
        "快递报销",
        "报销需要什么凭证",
        "budget",
        "budget forecast",
        "budget for scissors",
        "Python script to sync email and calendar",
        "Python async sqlite lock",
        "How is everything going?",
        "https://example.invalid/project",
        "KitePort 近7天最新进展",
        "KitePort 上个月进度",
        "KitePort 3月进度",
        "KitePort latest status last week",
        "KitePort progress? Skip the emails, please.",
        "KitePort 最新进展，只看笔记",
        "KitePort progress? No mail.",
        "KitePort and MoonBay status",
    ],
)
def test_regular_scope_and_time_constraints_keep_normal_retrieval(query):
    labels = [
        "报销",
        "报销流程",
        "Budget",
        "Budget Forecast",
        "Python",
        "Monday",
        "KitePort",
        "MoonBay",
    ]
    assert (
        parse_overview(query, [f"{n} · subject" for n in labels] + ["https://example.invalid"])
        is None
    )


@pytest.mark.parametrize(
    "name,sibling",
    [
        ("日历改造", "日历改造分部"),
        ("Mail Calendar", "Mail Calendar Next"),
        ("Blue Notes", "Blue Notes West"),
    ],
)
def test_only_neighbour_remains_even_when_calendar_repeats_its_subject(name, sibling):
    title = f"{sibling} · review"
    rows = [
        dict(id="other", source="calendar.local", title=title, snippet=title + "\nBook a room.")
    ]
    for q in (name, f"{name} latest status", f"{name} 近况，列出邮件、日历和笔记的来源。"):
        assert not HubStore._filter_raw_evidence_for_pack(rows, query=q)


def test_per_field_support_and_unanswered_extra_topics():
    rows = [
        dict(id="a", title="北帆｜来信", source="email.local", snippet="体验票已批复"),
        dict(id="b", title="北帆｜展板", source="notes.obsidian", snippet="入口改用三角旗"),
        dict(id="c", title="北帆｜彩排", source="calendar.local", snippet="下午四点集合"),
        dict(id="d", title="北帆｜物流", source="email.local", snippet="礼物已经送出"),
    ]

    def results(q):
        return {r["id"] for r in HubStore._filter_raw_evidence_for_pack(rows, query=q)}

    assert results("北帆的体验票、入口标识和彩排时间呢？") == {"a", "b", "c"}
    assert not results("北帆项目目前进度如何？请关注水文、土温和施肥计划。")
    assert results("北帆邮件进展如何？") == {"a", "d"}


@pytest.mark.parametrize(
    "name,sibling", [("Blue Notes", "Blue Notes West"), ("云雀笔记", "云雀笔记北区")]
)
def test_live_recall_keeps_exact_calendar_and_drops_neighbour_after_withdrawal(
    tmp_path, name, sibling
):
    store = HubStore(tmp_path)
    try:
        stamp = now_ms()
        for i, label in enumerate((name, sibling)):
            heading = f"{label} · meeting"
            store.ingest_event(
                RawEventIn(
                    id=f"ev_meeting_{i}",
                    t_start=stamp - 60_000,
                    t_end=stamp + 600_000,
                    valid_until=stamp + 1_200_000,
                    actor="self",
                    source="calendar.local",
                    kind="calendar_event",
                    context={"status": "confirmed", "consumption_mode": "live_state"},
                    content={"title": heading, "text": f"{heading}\nRoom {i}"},
                    provenance={
                        "connector": "rawmemory-connector-apple-calendar",
                        "source_id": str(i),
                    },
                    privacy={"tier": "shareable"},
                ),
                sync_md=False,
            )

        def recall(query):
            return execute_recall(store, query=query, max_tokens=4000)

        assert {r["title"] for r in store.get_live_working_context()} == {
            f"{name} · meeting",
            f"{sibling} · meeting",
        }
        before = recall(f"{name} latest status")
        assert [r["title"] for r in before["live_context"]] == [f"{name} · meeting"]
        assert sibling not in str(before)
        assert store.delete_raw("ev_meeting_0")["deleted"]
        assert [r["title"] for r in store.get_live_working_context()] == [f"{sibling} · meeting"]
        for query in (name, f"{name} 进展如何？"):
            after = recall(query)
            assert not after["raw_evidence"]
            assert not after["live_context"]
            assert sibling not in str(after)
    finally:
        store.close()


def test_unspaced_progress_query_preserves_scope_and_prose_mentions(tmp_path):
    store = HubStore(tmp_path)
    try:

        def ingest(key, title, body, project="sea", private=False):
            store.ingest_event(
                RawEventIn(
                    id=f"ev_compact_{key}",
                    t_start=now_ms() - 50_000,
                    kind="note",
                    source="notes.obsidian",
                    actor="self",
                    project=project,
                    content={"title": title, "text": body},
                    provenance={"connector": "fixture", "source_id": str(key)},
                    privacy={"tier": "local_only" if private else "shareable", "locked": private},
                ),
                sync_md=False,
            )

        ingest(1, "白帆计划 / 样品", "蓝色材料已到。")
        ingest(2, "白帆计划评审会", "讨论下一阶段排期。")
        ingest(3, "本周纪要", "刚收到白帆计划的样品，周五验收。")
        ingest(4, "白帆计划分部", "另一个团队。")
        ingest(5, "白帆计划升级版 · 通知", "另一个款式。")
        ingest(6, "白帆计划 / 草稿", "未公开。", private=True)
        ingest(7, "白帆计划 / 其他", "不在这个范围。", project="land")
        for query in ("白帆计划近况", "白帆计划最近有什么进展？", "白帆计划"):
            bundle = execute_recall(store, query=query, project="sea", max_tokens=3000)
            assert {r["id"] for r in bundle["raw_evidence"]} == {
                "ev_compact_1",
                "ev_compact_2",
                "ev_compact_3",
            }
            assert "分部" not in str(bundle)
            assert "升级版" not in str(bundle)
        for key in (1, 2, 3):
            assert store.delete_raw(f"ev_compact_{key}")["deleted"]
        after = execute_recall(store, query="白帆计划近况", project="sea", max_tokens=3000)
        assert not after["raw_evidence"]
        assert "分部" not in str(after)
        assert "升级版" not in str(after)
    finally:
        store.close()


def test_progress_questions_keep_meeting_titles_with_a_subtopic():
    rows = [
        dict(id="a", title="VioletPier Design Review: signoff", source="email.local"),
        dict(id="b", title="VioletPier Weekly Sync — Q2", source="calendar.local"),
        dict(id="c", title="VioletPier West · samples", source="notes.obsidian"),
        dict(id="d", title="VioletPierWest · samples", source="calendar.local"),
    ]
    for query in ("VioletPier", "What is the current status of VioletPier?"):
        hits = HubStore._filter_raw_evidence_for_pack(rows, query=query)
        assert {r["id"] for r in hits} == {"a", "b"}


def test_project_request_does_not_reuse_a_similar_heading_for_background():
    overview = parse_overview(
        "What is the latest progress on Copperplate?", ["Coppertype · Kerning Pass"]
    )
    assert overview
    assert not overview.matches_background("calendar.local", "Coppertype Foundry Review", "")


@pytest.mark.parametrize("query", ["VioletPier", "VioletPier 最新进展如何？"])
def test_task_identifier_does_not_hide_a_named_project_in_the_title(query):
    rows = [
        dict(id="spec", title="VioletPier · materials", source="notes.obsidian"),
        dict(id="issue", title="DES-12: VioletPier signoff", source="dev.linear"),
        dict(id="other", title="PearlBay / review", source="notes.obsidian", snippet="VioletPier"),
        dict(id="east", title="DES-9: VioletPier East · samples", source="dev.linear"),
    ]
    overview = parse_overview(query, [r["title"] for r in rows])
    assert overview
    hits = HubStore._filter_raw_evidence_for_pack(rows, query=query)
    assert {r["id"] for r in hits} == {"spec", "issue"}
    assert overview.matches_background("dev.linear", rows[1]["title"], "Approved.")


@pytest.mark.parametrize(
    "subject,titles",
    [
        ("Atlas", ("Atlas / spec", "Atlas Kickoff", "Atlas Follow-up: send deck")),
        ("青松", ("青松 · 总览", "青松上线 · 灰度清单", "青松上线验收会")),
    ],
)
def test_recurring_actions_are_not_sibling_projects(subject, titles):
    rows = [dict(id=str(i), title=title, source="notes.obsidian") for i, title in enumerate(titles)]
    rows.append(dict(id="other", title="PearlBay / review", source="email.local", snippet=subject))
    hits = HubStore._filter_raw_evidence_for_pack(rows, query=f"{subject} 进展如何？")
    assert {r["id"] for r in hits} == {"0", "1", "2"}


def _write_issue(store, n, key, title, *, stage="in_progress"):
    store.ingest_event(
        RawEventIn(
            id=f"ev_ticket_{n}",
            t_start=now_ms() - 60_000 + n,
            actor="self",
            source="dev.linear",
            kind="issue",
            project="board",
            content={"title": title, "text": f"{title}\nReady for review"},
            context={
                "issue_key": key,
                "work_lifecycle": stage,
                "agent_session_id": f"run-{n}",
                "execution_status": "completed",
                "assignee": f"reviewer-{n}",
            },
            provenance={"connector": "fixture", "source_id": str(n)},
            privacy={"tier": "shareable"},
        ),
        sync_md=False,
    )


@pytest.mark.parametrize(
    "subject,neighbour,pattern",
    [
        ("VioletPier", "VioletPier West", "{}: {} · signoff"),
        ("白帆计划", "白帆计划北区", "{}: {} · signoff"),
        ("HarborGrid", "HarborGridPlus", "[{}] {} — rollout"),
        ("林海计划", "林海计划分部", "[{}] {} — 公告"),
        ("港湾工坊", "港湾工坊北区", "{}: {}"),
        ("潮汐计划", "潮汐计划分部", "[{}] {}"),
    ],
)
def test_issue_relations_keep_named_project_and_exact_ticket_queries(
    tmp_path, subject, neighbour, pattern
):
    store = HubStore(tmp_path)
    try:
        for n, label in enumerate((subject, neighbour)):
            key = f"SAIL-{n + 12}"
            _write_issue(store, n, key, pattern.format(key, label))

        def keys(query):
            relations = recall_compact_relations(store, query=query)
            return {r["work_item_key"] for r in relations.get("work_items", [])}

        assert keys(None) == {"work_item:SAIL-12", "work_item:SAIL-13"}
        assert keys("SAIL-13") == {"work_item:SAIL-13"}
        questions = (subject, f"What is the current status of {subject}?")
        for query in questions:
            assert keys(query) == {"work_item:SAIL-12"}
            pack = execute_recall(store, query=query, max_tokens=4000)
            assert [r["id"] for r in pack["raw_evidence"]] == ["ev_ticket_0"]
            assert "ev_ticket_0" in str(pack["cross_channel_relations"])
            assert "ev_ticket_1" not in str(pack)
            assert neighbour not in str(pack)
        assert store.delete_raw("ev_ticket_0")["deleted"]
        for query in (*questions, f"{subject} 最新进展如何？"):
            assert not recall_compact_relations(store, query=query)
            pack = execute_recall(store, query=query, max_tokens=4000)
            assert not pack.get("raw_evidence")
            assert "ev_ticket_1" not in str(pack)
            assert neighbour not in str(pack)
        assert neighbour not in str(execute_recall(store, query=f"{subject} invoice", max_tokens=4000))
        assert keys("SAIL-13") == {"work_item:SAIL-13"}
    finally:
        store.close()


def test_shared_ticket_does_not_relabel_a_neighbours_latest_state(tmp_path):
    store = HubStore(tmp_path)
    try:
        _write_issue(store, 0, "SAIL-23", "SAIL-23: MoonBay · samples")
        _write_issue(store, 1, "SAIL-23", "SAIL-23: MoonBay East · samples", stage="closed")
        ticket = recall_compact_relations(store, query="SAIL-23")["work_items"][0]
        assert set(ticket["evidence_ids"]) == {"ev_ticket_0", "ev_ticket_1"}
        assert ticket["latest_stage"] == "closed"
        assert not recall_compact_relations(store, query="MoonBay").get("work_items")
        assert store.delete_raw("ev_ticket_1")["deleted"]
        current = recall_compact_relations(store, query="MoonBay")["work_items"][0]
        assert current["evidence_ids"] == ["ev_ticket_0"]
        assert current["latest_stage"] == "in_progress"
    finally:
        store.close()

@pytest.mark.parametrize("pattern", ["{}: 灰度发布清单", "[{}] 灰度发布清单"])
def test_explicit_key_does_not_fall_through_to_a_longer_key(tmp_path, pattern):
    store = HubStore(tmp_path)
    try:
        _write_issue(store, 1, "OPS-190", pattern.format("OPS-190"))
        _write_issue(store, 2, "OPS-19", pattern.format("OPS-19"))

        def read(query):
            return execute_recall(store, query=query, max_tokens=2400)

        assert "ev_ticket_2" in str(read("OPS-19"))
        assert store.delete_raw("ev_ticket_2")["deleted"]
        for question in ("OPS-19", "OPS-19 进展怎么样？", "What is the status of OPS-19?"):
            reply = read(question)
            assert not reply.get("raw_evidence")
            assert "OPS-190" not in str(reply)
        assert "ev_ticket_1" in str(read("OPS-190"))
    finally:
        store.close()
