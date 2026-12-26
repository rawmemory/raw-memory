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
    with browser_run(dist, profile, False) as (root, page, worker, origin, hub):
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
        page.get_by_text("已记下这个网页", exact=True).wait_for()
        receipt = page.locator("#context-hub-note-feedback")
        anchor, box = heading.bounding_box(), receipt.bounding_box()
        assert abs(anchor["x"] + anchor["width"] / 2 - box["x"] - box["width"] / 2) <= 1
        assert 5 <= box["y"] - anchor["y"] - anchor["height"] / 2 <= 12
        receipt.wait_for(state="detached", timeout=2200)
        heading.select_text()
        heading.click(button="right", position={"x": 24, "y": 25})
        selection = page.evaluate("getSelection().toString().trim()")
        assert selection == "Reading experiment"
        choose(worker, selectionText=selection)
        wait_for_events(root, page, lambda rows: len(notes(rows)) >= 2)
        page.get_by_text("已记下这段文字", exact=True).wait_for()
        assert receipt.count() == 1
        bounds = receipt.bounding_box()
        assert bounds["x"] >= 7 and bounds["y"] < 140 and bounds["width"] < 260
        assert page.evaluate("getSelection().toString().trim()") == selection
        page.get_by_role("button", name="撤销", exact=True).click()
        wait_for_events(root, page, lambda rows: len(notes(rows)) == 1)
        page.get_by_text("已撤销标记", exact=True).wait_for()
        assert receipt.bounding_box() == bounds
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
        page.get_by_text("此页未开启采集，未能标记", exact=True).wait_for()
        visit(origin + "/home?token=PRIVATE")
        card.click(button="right", position={"x": 16, "y": 48})
        choose(worker)
        wait_for_events(root, page, lambda rows: len(notes(rows)) >= 3)
        page.get_by_text("已记下这条帖子", exact=True).wait_for()
        page.goto("about:blank")
        rows = events(root)
        assert not any(r["kind"] == "feed_reaction" for r in rows)
        marks = notes(rows)
        assert "PRIVATE" not in str(marks)
        assert [r["context"]["note_target"] for r in marks] == ["page", "selection", "post"]
        assert all(r["context"]["action"] == "note" and r["privacy"]["locked"]
                   and r["privacy"]["tier"] == "shareable" and r["privacy"]["device_bound"] for r in marks)
        assert marks[0]["content"]["url"] == STORY and marks[1]["content"]["text"] == selection
        assert marks[2]["context"]["item_url"].endswith("/2")
        assert "Card number 2 " in marks[2]["content"]["text"]
        assert marks[2]["content"]["author"] == "Sample author"
        subprocess.run(
            [".venv/bin/python", __file__, "--check-workbench", str(root)],
            env={**os.environ, "HOME": str(root), "CFFIXED_USER_HOME": str(root)}, check=True, timeout=30,
        )
        # A modal makes controls outside it inert, even if their popover is visible.
        visit(STORY)
        page.set_viewport_size({"width": 330, "height": 245})
        page.emulate_media(reduced_motion="reduce")
        page.evaluate("""() => {
            const dialog = document.createElement('dialog');
            dialog.style.cssText = 'margin:0;inset:0;width:100%;max-width:none;height:100%;'
              + 'max-height:none;padding:0;border:0';
            dialog.textContent = 'Sample article';
            document.body.append(dialog);
            dialog.showModal();
        }""")
        page.mouse.click(322, 232, button="right")
        choose(worker)
        page.get_by_text("已记下这个网页", exact=True).wait_for()
        bounds = receipt.bounding_box()
        assert bounds["x"] + bounds["width"] <= 323 and bounds["y"] + bounds["height"] < 232
        page.get_by_role("button", name="撤销", exact=True).click()
        page.get_by_text("已撤销标记", exact=True).wait_for()
        page.evaluate("document.querySelector('dialog').close()")
        assert len(notes(events(root))) == 3

        # The same gesture while the isolated Hub is offline must not report delivery.
        hub.terminate()
        hub.wait(timeout=15)
        heading.click(button="right")
        choose(worker)
        page.get_by_text("已暂存，稍后自动写入", exact=True).wait_for(timeout=25_000)
        page.get_by_role("button", name="撤销", exact=True).click()
        page.get_by_text("已撤销标记", exact=True).wait_for(timeout=25_000)
        assert worker.evaluate("""async () => {
            const key = 'context_hub_event_spool_v1';
            return !(await chrome.storage.local.get(key))[key]?.some(e => e.kind === 'content_note');
        }""")
        print(json.dumps({"notes": len(marks), "noted_objects": 2, "site_reactions": 0, "undo_reapply": True,
                          "modal_undo": True, "offline_undo": True,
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
