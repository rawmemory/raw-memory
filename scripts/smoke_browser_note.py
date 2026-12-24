"""Exercise Note on offline Chromium fixtures through the local Hub and Workbench.

Chromium headless cannot select a native browser menu item. Verify registration
with the browser, right-click real DOM targets, then invoke the registered worker
listener in a throwaway extension copy. No code is injected into the shipping build.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

MENU_ID = "raw-memory-note"
TAP_LISTENER = """
(() => {
    const event = chrome.contextMenus.onClicked;
    const add = event.addListener.bind(event);
    self.testListeners = [];
    event.addListener = fn => { self.testListeners.push(fn); return add(fn); };
})();
"""


def choose(worker, **overrides):
    worker.evaluate("""async info => {
        const [tab] = await chrome.tabs.query({active:true, lastFocusedWindow:true});
        const click = {frameId:0, editable:false, pageUrl:tab.url, ...info};
        for (const listener of self.testListeners) await listener(click, tab);
    }""", {"menuItemId": MENU_ID, **overrides})


def verify_workbench(root: Path):
    from fastapi.testclient import TestClient

    from context_eval.workbench import create_workbench_app

    with TestClient(create_workbench_app(root / "data")) as client:
        def get(suffix):
            res = client.get("/api/channels/browser/objects" + suffix)
            res.raise_for_status()
            return res.json()

        items = get("?state=noted")["items"]
        assert len(items) == 2  # Same page, two distinct gestures. Plus one post.
        actions = []
        for item in items:
            relation = item["relationship"]
            assert relation["noted"]["value"] is True and relation["noted"]["evidence_id"]
            assert relation["liked"]["value"] is None and relation["saved"]["value"] is None
            history = get("/" + item["id"])["history"]
            actions.extend(e for e in history if e["action"] == "note")
        assert len(actions) == 3 and len({e["evidence_id"] for e in actions}) == 3
        assert not get("?state=saved")["items"] and not get("?state=liked")["items"]


def smoke(dist, profile):
    from bench_browser_attention import STORY, browser_run, events, wait_for_events

    recipe = json.loads(profile.read_text())
    with browser_run(dist, profile, False) as (root, page, worker, origin, _):
        def notes(rows):
            return [r for r in rows if r["kind"] == "content_note"]

        def visit(url, blocked=False):
            page.goto(url)
            for _ in range(50):
                status = worker.evaluate("""async () => {
                    const [tab] = await chrome.tabs.query({active:true, lastFocusedWindow:true});
                    return await chrome.tabs.sendMessage(tab.id, {type:'GET_PAGE_STATUS'}).catch(()=>null);
                }""")
                if status and status["blocked"] is blocked:
                    return
                page.wait_for_timeout(100)
            raise AssertionError("Timed out waiting for content script policy")

        visit(STORY)
        assert worker.evaluate("""async id => {
            await chrome.contextMenus.update(id, {});
            return self.testListeners.some(fn => chrome.contextMenus.onClicked.hasListener(fn));
        }""", MENU_ID)
        heading = page.locator("h1")
        heading.click(button="right")
        assert not notes(events(root))
        choose(worker, frameId=2)
        choose(worker, pageUrl=STORY + "/stale")
        choose(worker, editable=True)
        page.wait_for_timeout(250)
        assert not notes(events(root))

        page.evaluate("getSelection().removeAllRanges()")
        heading.click(button="right")
        choose(worker)
        wait_for_events(root, page, lambda rows: len(notes(rows)) >= 1)
        heading.select_text()
        heading.click(button="right", position={"x": 24, "y": 25})
        selection = page.evaluate("getSelection().toString().trim()")
        assert selection == "Reading experiment"
        choose(worker, selectionText=selection)
        wait_for_events(root, page, lambda rows: len(notes(rows)) >= 2)
        page.get_by_text("选段已标为对我有用").wait_for()
        page.get_by_role("button", name="撤销", exact=True).click()
        wait_for_events(root, page, lambda rows: len(notes(rows)) == 1)
        assert notes(events(root))[0]["context"]["note_target"] == "page"
        heading.select_text()
        heading.click(button="right", position={"x": 24, "y": 25})
        choose(worker, selectionText=selection)
        wait_for_events(root, page, lambda rows: len(notes(rows)) == 2)

        card = page.locator('[data-id="2"]')
        visit(origin + "/" + recipe["exclude"][0], blocked=True)
        card.click(button="right", position={"x": 16, "y": 48})
        choose(worker)
        page.wait_for_timeout(250)
        assert len(notes(events(root))) == 2
        visit(origin + "/home?token=PRIVATE")
        card.click(button="right", position={"x": 16, "y": 48})
        choose(worker)
        wait_for_events(root, page, lambda rows: len(notes(rows)) >= 3)
        page.goto("about:blank")
        rows = events(root)
        assert not any(r["kind"] == "feed_reaction" for r in rows)
        marks = notes(rows)
        assert "PRIVATE" not in str(marks)
        assert [r["context"]["note_target"] for r in marks] == ["page", "selection", "post"]
        assert all(r["context"]["action"] == "note" and r["privacy"]["locked"]
                   and r["privacy"]["tier"] == "local_only" for r in marks)
        assert marks[0]["content"]["url"] == STORY and marks[1]["content"]["text"] == selection
        assert marks[2]["context"]["item_url"].endswith("/2")
        assert "Card number 2 " in marks[2]["content"]["text"]
        assert marks[2]["content"]["author"] == "Sample author"
        subprocess.run(
            [".venv/bin/python", __file__, "--check-workbench", str(root)],
            env={**os.environ, "HOME": str(root), "CFFIXED_USER_HOME": str(root)}, check=True, timeout=30,
        )
        print(json.dumps({"notes": len(marks), "noted_objects": 2, "site_reactions": 0, "undo_reapply": True,
                          "native_menu_registered": True, "menu_callback_simulated": True}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, default=Path("extensions/browser/dist"))
    parser.add_argument("--profile", type=Path, default=os.environ.get("RAW_MEMORY_FEED_PROFILE"))
    args = parser.parse_args()
    if not args.profile:
        parser.error("Specify the public timeline profile via --profile or RAW_MEMORY_FEED_PROFILE")
    with tempfile.TemporaryDirectory(prefix="browser-note-") as work:
        dist = shutil.copytree(args.dist, Path(work) / "ext")
        worker = dist / "background.js"
        worker.write_text(TAP_LISTENER + worker.read_text())
        smoke(dist, args.profile)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--check-workbench":
        verify_workbench(Path(sys.argv[2]))
    else:
        main()
