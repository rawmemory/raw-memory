"""Open installed MV3 toolbar popups in disposable Chromium profiles.

Run with Python Playwright and Chromium after building the unpacked extensions.
With no arguments this checks extensions/browser/dist. Pass other unpacked
directories (including extracted release candidates) to check each build.
A normal tab with an explicit viewport cannot detect initial auto-size loops.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

from playwright.sync_api import sync_playwright


def toolbar_size(context) -> list[int]:
    page = context.pages[0]
    worker = next(iter(context.service_workers), None) or context.wait_for_event("serviceworker", timeout=10000)
    expected = worker.evaluate("chrome.runtime.getURL('popup.html')")
    session = context.new_cdp_session(page)
    replies = []

    def receive(event):
        reply = json.loads(event["message"])
        if event["sessionId"] == target and reply.get("id") == 1:
            replies.append(reply)

    worker.evaluate("chrome.action.openPopup()")
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        popups = [t for t in session.send("Target.getTargets")["targetInfos"] if t["url"] == expected]
        if popups:
            break
        page.wait_for_timeout(50)
    else:
        raise AssertionError("The toolbar popup did not open")
    popup, = popups
    target = session.send("Target.attachToTarget", {"targetId": popup["targetId"], "flatten": False})["sessionId"]
    session.on("Target.receivedMessageFromTarget", receive)
    # Measure only after layout. No simulated dimensions or extension API mocks.
    message = {"id": 1, "method": "Runtime.evaluate", "params": {
        "awaitPromise": True, "returnByValue": True,
        "expression": """(async () => {
            await new Promise(resolve => setTimeout(resolve, 500));
            const flush = await chrome.runtime.sendMessage({type: 'FLUSH_SPOOL'});
            return [innerWidth, innerHeight, document.body.scrollWidth, document.body.scrollHeight, flush];
        })()""",
    }}
    session.send("Target.sendMessageToTarget", {"sessionId": target, "message": json.dumps(message)})
    while not replies and time.monotonic() < deadline:
        page.wait_for_timeout(50)
    assert replies, "No measurement received from the toolbar"
    values = replies[0]["result"]["result"]["value"]
    result = values.pop()
    assert result.get("sent") == result.get("remaining") == 0, result
    return values


def verify(browser, build: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="popup-smoke-") as temp:
        root = Path(temp).resolve()
        ext = shutil.copytree(build, root / "extension")
        env = {key: os.environ[key] for key in ("PATH", "LANG") if key in os.environ}
        env.update(HOME=str(root), CFFIXED_USER_HOME=str(root), TMPDIR=str(root))
        context = browser.launch_persistent_context(
            str(root / "profile"), channel="chromium", headless=True, env=env,
            args=[f"--load-extension={ext}", f"--disable-extensions-except={ext}",
                  "--disable-background-networking", "--disable-quic",
                  "--host-resolver-rules=MAP * ~NOTFOUND", "--proxy-server=http://127.0.0.1:1",
                  "--proxy-bypass-list=<-loopback>"],
        )
        try:
            width, height, content, scroll = toolbar_size(context)
            print(build.name, width, height, content, scroll, flush=True)
            assert 320 <= width <= 400 and content <= width and 100 <= height <= 600
        finally:
            context.close()


if __name__ == "__main__":
    with sync_playwright() as pw:
        for path in sys.argv[1:] or ["extensions/browser/dist"]:
            verify(pw.chromium, Path(path))
