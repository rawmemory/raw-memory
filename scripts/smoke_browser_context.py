"""Opt-in MV3 smoke test against synthetic pages and an isolated loopback Hub.

Run after building extensions/browser/dist. Requires Python Playwright plus Chromium
and the repository .venv. BROWSER_SMOKE_EXECUTABLE optionally selects a Chromium
fork. Both the profile and the Hub live under a fresh temporary working directory.
BROWSER_SMOKE_WORKBENCH=1 selects the desktop server with all live probes disabled.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path

from playwright.sync_api import sync_playwright


def verify(root: Path) -> None:
    from bench_browser_attention import isolated_engine_command

    web = shutil.copytree("extensions/browser/dist", root / "ext")
    addr = socket.socket()
    addr.bind(("127.0.0.1", 0))
    port = str(addr.getsockname()[1])
    assert port not in {"8765", "8741"}
    addr.close()
    for f in list(web.glob("*.js")) + [web / "manifest.json"]:
        f.write_text(f.read_text().replace(":8765", ":" + port).replace(":8741", ":" + port))
    cmd = isolated_engine_command(root, int(port))
    log = (root / "uv.log").open("w")
    env = {**os.environ, "HOME": str(root), "CFFIXED_USER_HOME": str(root)}
    hub = None
    try:
        with sync_playwright() as p:
            context = p.chromium.launch_persistent_context(
                str(root / "user"),
                headless=True,
                timeout=12000,
                env={**env, "CFFIXED_USER_HOME": str(root)},
                **(
                    {"executable_path": os.environ["BROWSER_SMOKE_EXECUTABLE"]}
                    if "BROWSER_SMOKE_EXECUTABLE" in os.environ
                    else {"channel": "chromium"}
                ),
                args=[
                    f"--disable-extensions-except={web}",
                    f"--load-extension={web}",
                    "--no-proxy-server",
                    "--disable-background-networking",
                    "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
                ],
            )
            context.set_default_timeout(8000)

            def target(w):
                return w.url.endswith("/background.js") and w.evaluate(
                    "chrome.runtime.getManifest().name.startsWith('Read for Agent')"
                )

            worker = next((w for w in context.service_workers if target(w)), None)
            if not worker:
                worker = context.wait_for_event("serviceworker", predicate=target)

            def cfg(**kwargs):
                worker.evaluate(
                    """async patch => {
                  const key='context_hub_settings_v1', old=(await chrome.storage.local.get(key))[key];
                  await chrome.storage.local.set({[key]: {...old,...patch}});
                }""",
                    kwargs,
                )

            # Headless input does not wake an idle host. Override only this
            # test worker's idle query when idle. Keep actual tabs and window
            # focus, and leave the installed browser and OS state untouched.
            idle = worker.evaluate("chrome.idle.queryState(60)")
            print("Host idle state", idle)
            if idle != "active":
                worker.evaluate("() => { chrome.idle.queryState = async () => 'active' }")
                assert worker.evaluate("chrome.idle.queryState(60)") == "active"
            label = os.getenv("BROWSER_SMOKE_LABEL", "")
            cfg(
                minDwellMs=2000,
                browserLabel=label,
                sidebarEnabled=False,
                enabled=True,
                blockedDomains=[],
                clipPrivacyTier="auto",
            )
            for _ in range(50):
                if worker.evaluate("async()=> (await chrome.windows.getAll()).length"):
                    break
                time.sleep(0.1)
            else:
                worker.evaluate(
                    "chrome.windows.create({url:'about:blank',focused:true}).then(w=>w.id)"
                )
                time.sleep(1)
            page = context.new_page()
            page.bring_to_front()
            page.on("pageerror", lambda e: print("err", e))
            html = """<!doctype html><title>Fixture</title><style>article{height:2800px}</style>
            <button id="hit">CLICKLABEL</button><form onsubmit="event.preventDefault()"><input value="PRIVATEFORM"><button>Submit</button></form>
            <article><h1>Reliable observations</h1>
            <div hidden>PRIVATEHIDDEN</div><p contenteditable>PRIVATEEDIT</p>
            <p id="para">A synthetic paragraph on this test page for selection, copying and reading.
            This should have enough length to verify the body capture from the DOM.</p>
            <p>Tests are isolated from the personal profile. This is a whole new paragraph in a simulated article.</p></article>"""
            context.route(
                "https://docs.example.org/**",
                lambda r: r.fulfill(content_type="text/html", body=html),
            )
            page.goto("https://docs.example.org/page?token=PRIVATETOKEN#/a")
            page.wait_for_timeout(550)

            tid = worker.evaluate(
                "async () => (await chrome.tabs.query({})).find(t=>t.url.startsWith('https://docs.example.org')).id"
            )

            def message(typ):
                return worker.evaluate(
                    "([id,type])=>chrome.tabs.sendMessage(id,{type})", [tid, typ]
                )

            def items():
                return worker.evaluate(
                    "async ()=> (await chrome.storage.local.get('context_hub_event_spool_v1')).context_hub_event_spool_v1 || []"
                )

            def status():
                return message("GET_PAGE_STATUS")

            print(
                worker.evaluate(
                    "async ()=>[(await chrome.windows.getLastFocused()).focused,await chrome.idle.queryState(60)]"
                )
            )
            assert not status()["blocked"]
            page.click("#hit")
            page.wait_for_timeout(300)
            assert not items(), "activity on by default"
            cfg(recordActivity=True)
            page.wait_for_timeout(300)
            page.evaluate("document.querySelector('#hit').click()")
            page.wait_for_timeout(250)
            assert not items(), "synthetic click"
            page.click("#hit")
            page.click("form button")
            page.click("#para", click_count=3)
            page.evaluate("""document.addEventListener('copy',e=>e.preventDefault())""")
            page.wait_for_timeout(1460)
            page.keyboard.press("Meta+c")
            page.keyboard.press("Control+c")
            page.wait_for_timeout(250)
            page.mouse.wheel(0, 1800)
            page.wait_for_timeout(850)
            for _ in range(40):
                if status()["captured"]:
                    break
                page.wait_for_timeout(100)
            print(
                "snapshot",
                {
                    k: status()[k]
                    for k in ("captured", "spooled", "dwellMs", "excerptCount", "operationCount")
                },
                flush=True,
            )
            assert status()["captured"] and status()["spooled"]
            assert message("CAPTURE_NOW")["spooled"]
            page.wait_for_timeout(350)
            data = items()
            print(
                "queued",
                [
                    (x["kind"], x["context"].get("action"), x["context"].get("capture_trigger"))
                    for x in data
                ],
                flush=True,
            )
            status()
            assert "PRIVATE" not in json.dumps(data)
            assert len({x["context"]["visit_id"] for x in data}) == 1
            assert all("CLICKLABEL" not in str(x) for x in data if x["kind"] == "page_activity")
            hub = subprocess.Popen(cmd, env=env, stdout=log, stderr=log)
            for _ in range(80):
                page.wait_for_timeout(150)
                if hub.poll() is not None:
                    raise RuntimeError("hub failed")
                if "Uvicorn running" in (root / "uv.log").read_text():
                    break
            popup = context.new_page()
            popup.goto(worker.url.replace("background.js", "popup.html"))
            # A tab showing popup.html is not a real privileged toolbar popup.
            denied = popup.evaluate("chrome.runtime.sendMessage({type:'FLUSH_SPOOL'})")
            assert denied.get("ok") is False and denied.get("error") == "forbidden", denied
            popup.bring_to_front()
            page.wait_for_timeout(400)

            for _ in range(50):
                if not message("GET_PAGE_STATUS")["spooled"]:
                    break
                page.wait_for_timeout(150)
            assert not status()["spooled"]
            before = status()["dwellMs"]
            page.wait_for_timeout(650)
            assert status()["dwellMs"] - before < 100, "hidden time counted"
            popup.close()
            page.bring_to_front()
            page.wait_for_timeout(300)
            page.evaluate(
                "location.hash='/b';document.querySelector('h1').textContent='Second route'"
            )
            page.wait_for_timeout(450)
            page.click("#hit")
            print("pin 2", message("CAPTURE_NOW"))
            page.wait_for_timeout(650)
            queued = {item["provenance"]["source_id"] for item in data}
            cfg(blockedDomains=["example.org"])
            page.wait_for_timeout(400)
            assert status()["blocked"]
            assert not message("CAPTURE_NOW")["ok"]
            page.click("#hit")
            page.wait_for_timeout(300)
            assert not items()
            context.close()
        with sqlite3.connect(root / "data" / "hub.sqlite3") as db:
            rows = list(
                db.execute(
                    "select event_json,privacy_tier from raw_events where source='browser' and deleted=0"
                )
            )
        events = [json.loads(r[0]) for r in rows]
        print(
            "hub events",
            [
                (x["kind"], x["context"].get("action"), x["context"].get("capture_trigger"))
                for x in events
            ],
        )
        assert queued <= {item["provenance"]["source_id"] for item in events}
        assert "PRIVATE" not in str(events)
        actions = [e for e in events if e["kind"] == "page_activity"]
        assert actions and all(e["privacy"]["tier"] == "shareable" and e["privacy"]["locked"]
                               and e["privacy"]["device_bound"] is True for e in actions)
        assert len({x["context"]["visit_id"] for x in events}) == 2
        assert len({x["context"]["page_ref"] for x in events}) == 2
        assert len({x["context"]["tab_ref"] for x in events}) == 1
        assert all(x["context"].get("browser", "") == label for x in events)
        if label:
            assert all(x["context"]["browser_source"] == "user_label" for x in events)
        assert {x["context"].get("capture_trigger") for x in events if x["kind"] == "excerpt"} == {
            "implicit_selection",
            "implicit_copy",
        }
        assert {"button_click", "submit", "scroll"} <= {x["context"].get("action") for x in events}
        assert sum(x["kind"] == "page_pin" for x in events) == 2
        assert sum(x["kind"] == "page_read" for x in events) >= 1
        print("PASS", len(rows))
    finally:
        log.close()
        if hub:
            hub.terminate()
            hub.wait(timeout=15)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="browser-mv3-smoke-") as tmp:
        verify(Path(tmp))
