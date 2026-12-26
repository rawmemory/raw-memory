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
