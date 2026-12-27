"""Capitalized words can name just one of the things in a user's question."""

import pytest

from context_hub.overview_query import parse_overview
from context_hub.store import HubStore


@pytest.mark.parametrize(
    "query",
    [
        "整理彩排流程、设备清单和 Rose Garden 录入规范，需要列出具体要求。",
        "Find the distribution checklist, equipment requirements and Rose Garden rehearsal schedule.",
    ],
)
def test_inline_phrase_is_not_a_filter_for_the_entire_request(query):
    rows = [
        {
            "id": "venue",
            "source": "calendar.local",
            "title": "Rose Garden rehearsal schedule",
            "snippet": "Rose Garden 演出时间和录入规范",
        },
        {
            "id": "supply",
            "source": "notes.obsidian",
            "title": "Distribution checklist and equipment requirements",
            "snippet": "彩排流程和设备清单。活动需要电影屏幕。",
        },
    ]
    assert parse_overview(query, [row["title"] for row in rows]) is None
    hits = HubStore._filter_raw_evidence_for_pack(rows, query=query)
    assert {r["id"] for r in hits} == {"venue", "supply"}


@pytest.mark.parametrize(
    "query",
    [
        "What is the current status of Rose Garden?",
        "How is the equipment check for the Rose Garden project going?",
        "Rose Garden 的设备清单有哪些？",
        "请帮我看看 Rose Garden 项目的设备清单。",
    ],
)
def test_explicit_project_scope_survives_an_unlabelled_title(query):
    overview = parse_overview(query, ["Rose Garden rehearsal schedule", "Rose Garden West"])
    assert overview and overview.matches_title("Rose Garden rehearsal schedule")
    assert not overview.matches_title("Rose Garden West")


@pytest.mark.parametrize(
    ("question", "title", "sibling"),
    [
        ("星港最新进度如何？", "【星港】方案评审：二期", "【星港海外版】方案评审：二期"),
        ("远星进展如何？", "【远星】灯具采购", "【远星图册】灯具采购"),
        ("清风工作室进展如何？", "「清风工作室」现场统筹", "「清风工作室分部」现场统筹"),
        ("Blue Cliff latest status?", "[Blue Cliff] • shipping", "[Blue Cliff North] • shipping"),
        ("What is the latest progress for Maple Bay?", "[Maple Bay] 迁移验收", "[Maple Bay 2] 迁移验收"),
        ("Pulse/Core latest updates?", "Pulse/Core · latency review", "Pulse/CoreX · latency review"),
        ("How is Paper/Light going?", "Paper/Light · shipment", "Paper/Light North · shipment"),
    ],
)
def test_explicit_heading_and_repository_slug_survive_withdrawal(question, title, sibling):
    rows = [
        dict(id="match", source="notes.obsidian", title=title),
        dict(id="other", source="notes.obsidian", title=sibling),
    ]
    hits = HubStore._filter_raw_evidence_for_pack(rows, query=question)
    assert [r["id"] for r in hits] == ["match"]
    assert not HubStore._filter_raw_evidence_for_pack(rows[1:], query=question)


@pytest.mark.parametrize(
    ("query", "title"),
    [
        ("How is the team doing?", "[team] logistics"),
        ("https://site.invalid/guide/faq", "guide/faq · welcome"),
        ("Review src/lib/module release status", "src/lib/module · review"),
        ("Review document / budget for the last week", "document / budget"),
        ("【星港】和【云河】项目进度", "【星港】运营会议"),
        ("澄海本月进度如何？", "澄海｜验收步骤"),
    ],
)
def test_heading_inference_ignores_paths_and_unscoped_requests(query, title):
    assert parse_overview(query, [title, "【云河】运营会议"]) is None


@pytest.mark.parametrize(
    ("query", "parent"),
    [
        ("What is the current status of Atlas One?", "Atlas · registration"),
        ("Atlas One status?", "[Atlas] launch"),
        ("星火新芽进展如何？", "星火｜活动记录"),
        ("星火新芽项目最新进度？", "【星火】方案评审"),
        ("Pulse/Core latest status?", "Pulse · release"),
        ("Pulse/Core latest status?", "Pulse/CoreX · release"),
    ],
)
def test_parent_is_not_a_replacement_for_a_withdrawn_subproject(query, parent):
    other = dict(id="parent", source="notes.obsidian", title=parent)
    assert not HubStore._filter_raw_evidence_for_pack([other], query=query)
    intent = parse_overview(query, [parent])
    assert intent and not intent.matches_title(parent)


@pytest.mark.parametrize(
    ("query", "title"),
    [
        ("Atlas Project status?", "Atlas · launch"),
        ("Atlas Latest Updates", "Atlas · launch"),
        ("Atlas Meeting progress?", "Atlas · launch"),
        ("星火最近进展如何？", "星火｜活动记录"),
        ("星火项目最新进度？", "星火｜活动记录"),
        ("星火的进展呢？", "星火｜活动记录"),
        ("星火研发进展如何？", "星火｜活动记录"),
    ],
)
def test_question_words_do_not_extend_the_project_name(query, title):
    intent = parse_overview(query, [title])
    assert intent is None or intent.matches_title(title)
