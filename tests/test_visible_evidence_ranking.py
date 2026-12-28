"""A full-text hit can have little query evidence left in its projected excerpt."""
import pytest

from context_hub.store import HubStore, extract_salient_query_units


@pytest.mark.parametrize("guard", ["none", "new_source", "pinned", "weaker", "tie", "single_source", "missing"])
def test_visible_excerpt_respects_protected_order_and_channel_coverage(guard):
    units = extract_salient_query_units("orchard telescope glacier committee")
    rows = [
        {"id": str(i), "source": source, "snippet": snippet}
        for i, (source, snippet) in enumerate([
            ("a", "orchard telescope"), ("b", "telescope glacier"), ("c", "orchard"),
            ("a", "committee"), ("a", "partial view"), ("b", "telescope glacier committee"),
        ])
    ]
    if guard == "new_source":
        rows[3]["source"] = "d"
    elif guard == "weaker":
        rows[5]["snippet"] = "committee glacier"
    elif guard == "tie":
        rows[3]["snippet"] = rows[5]["snippet"]
    elif guard == "missing":
        rows[5].pop("snippet")
    elif guard == "single_source":
        for row in rows:
            row["source"] = "a"
    saved = [dict(row) for row in rows]
    ranked = HubStore._prefer_readable_excerpt(rows, units, {"3"} if guard == "pinned" else set())
    assert rows == saved
    assert [row["id"] for row in ranked] == list("012534" if guard == "none" else "012345")
    assert {row["source"] for row in ranked[:4]} >= {row["source"] for row in rows[:4]}
