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
from contextlib import contextmanager
from pathlib import Path

from playwright.sync_api import sync_playwright


class ToolbarPopup:
    """Drive a real toolbar target, which Playwright does not expose as a Page."""

    def __init__(self, page, session, target: str) -> None:
        self.page = page
        self.session = session
        self.target = target
        self.sequence = 0
        self.replies = {}

        def receive(event):
            if event["sessionId"] == target:
                reply = json.loads(event["message"])
                if "id" in reply:
                    self.replies[reply["id"]] = reply

        session.on("Target.receivedMessageFromTarget", receive)

    def send(self, method: str, **params):
        self.sequence += 1
        message = {"id": self.sequence, "method": method, "params": params}
        self.session.send(
            "Target.sendMessageToTarget", {"sessionId": self.target, "message": json.dumps(message)}
        )
        deadline = time.monotonic() + 8
        while self.sequence not in self.replies:
            if time.monotonic() >= deadline:
                raise AssertionError(f"Toolbar did not reply to {method}")
            self.page.wait_for_timeout(20)
        reply = self.replies.pop(self.sequence)
        assert "error" not in reply, reply.get("error")
        return reply["result"]

    def evaluate(self, expression: str):
        result = self.send(
            "Runtime.evaluate", expression=expression, awaitPromise=True, returnByValue=True
        )
        assert "exceptionDetails" not in result, result.get("exceptionDetails")
        return result["result"]["value"]

    def wait_for(self, expression: str) -> None:
        deadline = time.monotonic() + 6
        while not self.evaluate(expression):
            if time.monotonic() >= deadline:
                raise AssertionError(f"Toolbar condition failed: {expression}")
            self.page.wait_for_timeout(40)

    def click(self, selector: str) -> None:
        # Hit-test visible controls after scrolling. Send actual pointer input
        # so the packaged listeners, focus and permission checks all run.
        point = self.evaluate(
            """(async () => {
          const el = document.querySelector("""
            + json.dumps(selector)
            + """);
          if (!el || el.disabled) return null;
          el.scrollIntoView({block:'center', behavior:'instant'});
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
          const r = el.getBoundingClientRect();
          const x = r.x + r.width / 2, y = r.y + r.height / 2;
          return r.width && r.height && el.contains(document.elementFromPoint(x,y)) ? {x,y} : null;
        })()"""
        )
        assert point, f"Toolbar control is not clickable: {selector}"
        for kind in ("mousePressed", "mouseReleased"):
            self.send("Input.dispatchMouseEvent", type=kind, button="left", clickCount=1, **point)


@contextmanager
def toolbar_popup(page, worker):
    """Attach only to the new popup opened by this extension's toolbar action."""
    expected = worker.evaluate("chrome.runtime.getURL('popup.html')")
    session = page.context.new_cdp_session(page)

    def targets():
        return {
            t["targetId"]
            for t in session.send("Target.getTargets")["targetInfos"]
            if t["url"] == expected
        }

    try:
        previous = targets()
        worker.evaluate("chrome.action.openPopup()")
        deadline = time.monotonic() + 8
        while not (opened := targets() - previous):
            if time.monotonic() >= deadline:
                raise AssertionError("The toolbar popup did not open")
            page.wait_for_timeout(50)
        (popup,) = opened
        target = session.send("Target.attachToTarget", {"targetId": popup, "flatten": False})[
            "sessionId"
        ]
        try:
            yield ToolbarPopup(page, session, target)
        finally:
            if popup in targets():
                session.send("Target.closeTarget", {"targetId": popup})
    finally:
        session.detach()


def toolbar_size(context, *, store: bool) -> list[int]:
    worker = next(iter(context.service_workers), None) or context.wait_for_event(
        "serviceworker", timeout=10000
    )
    with toolbar_popup(context.pages[0], worker) as popup:
        # Measure only after layout. No simulated dimensions or extension API mocks.
        values = popup.evaluate("""(async () => {
            await new Promise(resolve => setTimeout(resolve, 500));
            const flush = await chrome.runtime.sendMessage({type: 'FLUSH_SPOOL'});
            return [innerWidth, innerHeight, document.body.scrollWidth, document.body.scrollHeight, flush];
        })()""")
        result = values.pop()
        if store:
            # The store edition must stay dormant until the two consent steps.
            assert result == {"ok": False, "reason": "disabled"}, result
            assert worker.evaluate("chrome.scripting.getRegisteredContentScripts()") == []
        else:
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
            executable_path=os.environ.get("RAW_MEMORY_TEST_CHROMIUM"),
            args=[f"--load-extension={ext}", f"--disable-extensions-except={ext}",
                  "--disable-background-networking", "--disable-quic",
                  "--host-resolver-rules=MAP * ~NOTFOUND", "--proxy-server=http://127.0.0.1:1",
                  "--proxy-bypass-list=<-loopback>"],
        )
        try:
            manifest = json.loads((ext / "manifest.json").read_text())
            store = bool(manifest.get("optional_host_permissions")) and not manifest.get("content_scripts")
            width, height, content, scroll = toolbar_size(context, store=store)
            print(build.name, width, height, content, scroll, flush=True)
            assert 320 <= width <= 400 and content <= width and 100 <= height <= 600
        finally:
            context.close()


if __name__ == "__main__":
    with sync_playwright() as pw:
        for path in sys.argv[1:] or ["extensions/browser/dist"]:
            verify(pw.chromium, Path(path))
