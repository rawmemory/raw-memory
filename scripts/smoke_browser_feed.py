"""Exercise scoped feed captures from trusted browser clicks through the Workbench.

Run from the repository root with Python Playwright and Chromium. Build dist with
RAW_MEMORY_FEED_PROFILE set to the public timeline observer.json and keep its
synthetic fixture.html alongside it. The extension profile, Hub and Workbench
data are temporary. Only the OS idle signal is simulated by browser_run.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from collections import defaultdict
from pathlib import Path

# Each key is a fixture card number. Capture positive states, explicit reversals
# and uncertain outcomes on different cards in one visit.
EXPECTED = {
    1: [("save", "ui_transition"), ("unsave", "ui_transition")],
    2: [("like", "ui_transition")],
    3: [("save", "ui_transition")],
    4: [("like", "rolled_back")],
    5: [("save", "unconfirmed")],
    6: [],  # Passive exposure. The fixture also sends an untrusted scripted click.
    7: [("like", "ui_transition"), ("unlike", "ui_transition")],
}


def number(url: str) -> int:
    return int(url.rsplit("/", 1)[-1])


def check_workbench(root: Path) -> None:
    """Run inside the project venv against the same temporary Hub database."""
    from contextlib import closing

    from fastapi.testclient import TestClient

    from context_eval.workbench import create_workbench_app
    from context_hub.delivery import external_delivery
    from context_hub.store import HubStore

    with closing(HubStore(root / "data")) as store, TestClient(create_workbench_app(root / "data")) as client:
        def get(suffix=""):
            response = client.get("/api/channels/browser/objects" + suffix)
            response.raise_for_status()
            return response.json()

        def selected(state):
            return [number(item["url"]) for item in get("?state=" + state)["items"]]

        data = get()
        assert selected("liked") == [2] and selected("saved") == [3]
        assert selected("rolled_back") == [4] and selected("unconfirmed") == [5]
        local = store.list_raw(sources=["browser"], agent=True)
        assert {r["kind"] for r in local} >= {"feed_view", "feed_reaction"}
        with external_delivery():
            assert not store.list_raw(sources=["browser"], agent=True)
        assert len(data["items"]) == len(EXPECTED)
        for item in data["items"]:
            key = number(item["url"])
            assert f"Card number {key} " in item["text"]
            assert item["author"] == "Sample author"
            assert item["relationship"]["liked"]["value"] is {2: True, 7: False}.get(key)
            assert item["relationship"]["saved"]["value"] is {1: False, 3: True}.get(key)
            history = get("/" + item["id"])["history"]
            assert all(event["evidence_id"] for event in history)
            actions = [(event["action"], event["evidence"]) for event in reversed(history) if event["action"]]
            assert actions == EXPECTED[key], (key, actions)
        quality = data["quality"]
        assert quality["linked_actions"] == quality["eligible_actions"] == sum(map(len, EXPECTED.values()))
        print(json.dumps({"verified_cards": len(data["items"]), "quality": quality, "excluded_path_events": 0}))


def check_evidence(rows, private_path):
    views, actions = {}, defaultdict(list)
    assert "PRIVATE" not in str(rows) and private_path not in str(rows)
    for row in rows:
        assert row["privacy"]["tier"] == "shareable" and row["privacy"]["locked"] is True
        assert row["privacy"]["device_bound"] is True
        ctx = row["context"]
        if row["kind"] == "feed_view":
            key = number(ctx["item_url"])
            assert key not in views, "checkpoints must extend the original exposure"
            views[key] = row
        elif row["kind"] == "feed_reaction":
            assert not row["content"].get("text") and not row["content"].get("title")
            actions[number(ctx["item_url"])].append(row)
    assert set(views) == set(EXPECTED), list(views)
    assert set(actions) == {k for k, pairs in EXPECTED.items() if pairs}, list(actions)
    for key, expected in EXPECTED.items():
        view = views[key]
        assert f"Card number {key} " in view["content"]["text"]
        duration = view["context"]["item_visible_ms"]
        if key == 7:
            assert duration == 0
        else:
            assert duration >= 750
        observed = [(e["context"]["reaction"], e["context"]["reaction_evidence"]) for e in actions[key]]
        assert observed == expected, (key, observed)
        for action in actions[key]:
            ctx = action["context"]
            assert ctx["visit_id"] == view["context"]["visit_id"]
            assert ctx["item_ref"] == view["context"]["item_ref"]
            assert view["provenance"]["source_id"].endswith(f"#view-{ctx['view_seq']}")
        if len(expected) == 2:
            assert actions[key][1]["t_start"] - actions[key][0]["t_start"] < 750


def blocked(worker):
    return worker.evaluate("""async () => {
        const [tab] = await chrome.tabs.query({active: true, lastFocusedWindow: true});
        return (await chrome.tabs.sendMessage(tab.id, {type: 'GET_PAGE_STATUS'})).blocked;
    }""")


def main():
    from bench_browser_attention import browser_run, wait_for_events

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, default=Path("extensions/browser/dist"))
    parser.add_argument("--profile", type=Path, default=os.environ.get("RAW_MEMORY_FEED_PROFILE"))
    args = parser.parse_args()
    if not args.profile:
        parser.error("Specify --profile or RAW_MEMORY_FEED_PROFILE")
    recipe = json.loads(args.profile.read_text())
    private_path = "/" + recipe["exclude"][0]
    with browser_run(args.dist, args.profile, False) as (root, page, worker, origin, _):
        page.set_viewport_size({"width": 1080, "height": 948})
        page.goto(origin + "/home?token=PRIVATE")
        # Six fully visible cards. Only the button on the seventh card is in
        # reach. A click here must retain the content without inventing dwell.
        page.add_style_tag(content="""
            article { position: relative; height: 148px; }
            [data-id="7"] .like { position: absolute; right: 8px; top: 5px; }
        """)
        page.wait_for_timeout(950)
        assert blocked(worker) is False
        page.evaluate("""() => {
            document.querySelector('[data-id="4"] .like').dataset.revert = 'yes';
            document.querySelector('[data-id="5"] .save').dataset.fail = 'yes';
            document.querySelector('[data-id="6"] .save').click(); // untrusted
        }""")
        for key, control in ((7, "like"), (1, "save"), (2, "like"), (3, "save"), (4, "like"), (5, "save")):
            button = page.locator(f'[data-id="{key}"] .{control}')
            if key in (1, 7):
                # Both trusted clicks share one stability check. A short delay
                # keeps their timestamps distinct within the rapid reversal.
                button.dblclick(delay=30)
            else:
                button.click()
        assert page.evaluate("scrollY") == 0
        count = sum(map(len, EXPECTED.values()))
        # Every click should have content in the Hub before leaving the feed.
        public = wait_for_events(root, page, lambda rows: sum(r["kind"] == "feed_reaction" for r in rows) >= count)
        saved = {number(r["context"]["item_url"]) for r in public if r["kind"] == "feed_view"}
        assert {k for k, pairs in EXPECTED.items() if pairs} <= saved
        page.goto(origin + private_path)
        page.wait_for_timeout(950)
        assert blocked(worker) is True
        page.locator(".like").first.click()
        page.locator(".save").first.click()
        page.wait_for_timeout(1500)
        page.goto("about:blank")
        rows = wait_for_events(root, page, lambda rr: sum(e["kind"] == "feed_view" for e in rr) >= len(EXPECTED))
        check_evidence(rows, private_path)
        assert not worker.evaluate("""async () =>
            (await chrome.storage.local.get('context_hub_event_spool_v1')).context_hub_event_spool_v1?.length""")
        subprocess.run(
            [".venv/bin/python", "-c", "import sys;from pathlib import Path;sys.path.insert(0,'scripts');"
             "from smoke_browser_feed import check_workbench;check_workbench(Path(sys.argv[1]))", str(root)],
            env={**os.environ, "HOME": str(root), "CFFIXED_USER_HOME": str(root)}, check=True, timeout=30,
        )


if __name__ == "__main__":
    main()
