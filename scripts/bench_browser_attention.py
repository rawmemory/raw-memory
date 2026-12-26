"""Offline MV3 browser/Hub acceptance and paired overhead measurements.

Build dist with RAW_MEMORY_FEED_PROFILE pointing at a community observer.json
with an adjacent synthetic fixture.html. No signed-in sites or live user data.
Run from the repository root with a Playwright Python and Chromium installation.
The Hub is always launched from the repository's .venv in a temporary HOME.
Set BROWSER_SMOKE_WORKBENCH=1 to use the desktop Workbench routes on the same fixtures.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

STORY = "https://reading.example.org/story"
ARTICLE = """<!doctype html><meta charset=utf-8><title>Offline story</title>
<article style="max-width:380px;line-height:2">
<h1>Reading experiment</h1><input value="PRIVATE"><span hidden>PRIVATE</span>
<p>""" + "海风和雨。Testing the visibility of a long story on a local page. " * 150 + """
</p><a id=next href="/next">Second story</a></article>"""


def events(root):
    with sqlite3.connect(root / "data" / "hub.sqlite3") as db:
        rows = db.execute(
            "SELECT event_json FROM raw_events WHERE source='browser' AND deleted=0 ORDER BY t_start,id"
        )
        return [json.loads(row[0]) for row in rows]


def isolated_engine_command(root: Path, port: int) -> list[str]:
    data = f"Path({str(root / 'data')!r})"
    if os.environ.get("BROWSER_SMOKE_WORKBENCH") == "1":
        imports = "from context_eval.workbench import create_workbench_app"
        app = f"create_workbench_app({data}, enable_plugin_scheduler=False, allow_collector_probes=False)"
    else:
        imports = "from context_hub.api import create_app"
        app = f"create_app({data})"
    return [
        ".venv/bin/python", "-c",
        f"import uvicorn; from pathlib import Path; {imports}; "
        f"uvicorn.run({app}, host='127.0.0.1', port={int(port)})",
    ]


def wait_for_hub(root, port):
    env = {**os.environ, "HOME": str(root), "CFFIXED_USER_HOME": str(root)}
    cmd = isolated_engine_command(root, port)
    with (root / "hub.log").open("w") as log:
        hub = subprocess.Popen(cmd, env=env, stdout=log, stderr=log)
    for _ in range(150):
        if hub.poll() is not None:
            raise RuntimeError((root / "hub.log").read_text()[-600:])
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                return hub
        except OSError:
            time.sleep(0.1)
    hub.terminate()
    hub.wait(15)
    raise RuntimeError("Isolated Hub did not start")


@contextmanager
def browser_run(dist: Path, profile: Path, accelerated: bool):
    recipe = json.loads(profile.read_text())
    origin = "https://" + recipe["hosts"][0]
    fixture = profile.with_name("fixture.html").read_text()
    with tempfile.TemporaryDirectory(prefix="reading-trace-") as work, sync_playwright() as pw:
        root = Path(work)
        web = shutil.copytree(dist, root / "ext")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        assert port not in (8765, 8741)
        for f in [*web.glob("*.js"), web / "manifest.json"]:
            f.write_text(f.read_text().replace(":8765", f":{port}").replace(":8741", f":{port}"))
        background = web / "background.js"
        # Headless input does not wake an idle OS. Stub only this test profile's
        # OS signal before worker startup, including its first idle notification.
        background.write_text(
            "chrome.idle.queryState=async ()=>'active';"
            "chrome.idle.onStateChanged.addListener=fn=>{self.simulateIdle=fn};\n"
            + background.read_text()
        )
        hub = wait_for_hub(root, port)
        try:
            context = pw.chromium.launch_persistent_context(
                str(root / "user"), headless=True, channel="chromium",
                viewport={"width": 1080, "height": 800},
                env={**os.environ, "HOME": str(root), "CFFIXED_USER_HOME": str(root)},
                args=[
                    f"--disable-extensions-except={web}", f"--load-extension={web}",
                    "--no-proxy-server", "--disable-background-networking",
                    "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
                ],
            )
            context.set_default_timeout(8000)

            def serve(route):
                req = route.request
                if req.url.startswith(f"http://127.0.0.1:{port}/"):
                    route.continue_()
                elif req.resource_type == "document" and req.url.startswith(origin + "/"):
                    route.fulfill(content_type="text/html", body=fixture)
                elif req.resource_type == "document" and urlsplit(req.url).hostname == "reading.example.org":
                    route.fulfill(content_type="text/html", body=ARTICLE)
                else:
                    route.abort()

            context.route("**/*", serve)
            worker = next(iter(context.service_workers), None) or context.wait_for_event("serviceworker")
            assert worker.url.endswith("/background.js")
            # Only headless OS-idle state is synthetic. Window focus, visibility,
            # click handlers, SPA navigation, the queue and HTTP delivery are real.
            assert worker.evaluate("chrome.idle.queryState(60)") == "active"
            if accelerated:
                worker.evaluate("""async () => {
                  const k='context_hub_settings_v1';
                  await chrome.storage.local.set({[k]:{...(await chrome.storage.local.get(k))[k],
                    minDwellMs:2000, sidebarEnabled:false}});
                }""")
            page = context.new_page()
            page.bring_to_front()
            yield root, page, worker, origin, hub
            context.close()
            errors = [line for line in (root / "hub.log").read_text().splitlines()
                      if "/events/batch" in line and " 20" not in line.split("HTTP/1.1")[-1]]
            assert not errors, errors[:3]
        except Exception:
            print("Hub log", (root / "hub.log").read_text()[-900:])
            raise
        finally:
            hub.terminate()
            hub.wait(15)


def wait_for_events(root, page, condition):
    for _ in range(60):
        rows = events(root)
        if condition(rows):
            return rows
        page.wait_for_timeout(100)
    raise AssertionError(Counter(e["kind"] for e in events(root)))


def verify(dist, profile, full, preview=None):
    with browser_run(dist, profile, not full) as (root, page, worker, origin, _):
        page.goto(origin + "/home?token=PRIVATE")
        page.wait_for_timeout(1050)
        first = page.locator("article").first
        like = first.locator(".like")
        like.click()
        page.wait_for_timeout(820)
        like.click()
        page.wait_for_timeout(820)
        first.locator(".share").evaluate("button=>button.dataset.revert='yes'")
        first.locator(".share").click()
        page.wait_for_timeout(800)
        first.locator(".save").click()
        page.wait_for_timeout(90)
        first.locator(".save").click()
        page.wait_for_timeout(820)
        # A recycled card and a second card that never entered the viewport.
        page.evaluate("fill(document.querySelectorAll('article')[1], 201)")
        page.wait_for_timeout(1050)
        page.click("#go1")
        page.wait_for_url(STORY + "**")
        page.wait_for_timeout(1600)
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(1600)
        other = page.context.new_page()
        other.bring_to_front()
        page.wait_for_timeout(700)
        before = events(root)
        page.wait_for_timeout(2200)
        assert before == events(root), "hidden tab emitted additional observations"
        page.bring_to_front()
        page.wait_for_timeout(30_500 if full else 3500)
        page.click("#next")
        page.wait_for_url("**/next")
        page.wait_for_timeout(2600)
        page.goto(origin + "/messages")
        page.wait_for_timeout(1500)
        page.locator(".like").first.click()
        page.wait_for_timeout(950)
        page.goto("about:blank")
        page.wait_for_timeout(600)
        rows = wait_for_events(root, page, lambda rr: any(e["kind"] == "page_read" for e in rr))
        print("observations", Counter(e["kind"] for e in rows), flush=True)
        assert "PRIVATE" not in str(rows) and "/messages" not in str(rows)
        assert not any(e["kind"] in {"page_activity", "page_pin", "excerpt"} for e in rows)
        views = [e for e in rows if e["kind"] == "feed_view"]
        posts = {e["context"]["item_url"].split("/")[-1]: e for e in views}
        assert set(posts) == {"1", "2", "3", "4", "5", "201"}, list(posts)
        assert len(views) == 6 and all(e["context"]["item_visible_ms"] > 750 for e in views)
        for key, e in posts.items():
            assert f"Card number {key} " in e["content"]["text"]
            assert e["content"]["author"] == "Sample author"
            assert e["context"]["item_published_at_ms"] == 1767268800000
        actions = [e["context"] for e in rows if e["kind"] == "feed_reaction"]
        assert [(a["reaction"], a["reaction_evidence"]) for a in actions] == [
            ("like", "ui_transition"), ("unlike", "ui_transition"), ("repost", "rolled_back"),
            ("save", "ui_transition"), ("unsave", "ui_transition"),
        ], actions
        assert all(a["item_ref"] == posts["1"]["context"]["item_ref"] for a in actions)
        assert all(posts["1"]["provenance"]["source_id"].endswith(f"#view-{a['view_seq']}") for a in actions)
        links = [e["context"] for e in rows if e["kind"] == "link_follow"]
        assert len(links) == 2, links
        assert links[0]["from_item"] == posts["1"]["context"]["item_ref"]
        assert links[0]["from_visit"] == posts["1"]["context"]["visit_id"]
        articles = [e for e in rows if e["kind"] == "page_read"]
        assert len(articles) == 1
        ctx = articles[0]["context"]
        assert ctx["han_chars"] == 600 and ctx["latin_words"] >= 1500, ctx
        assert ctx["visit_id"] == links[0]["visit_id"] == links[1]["from_visit"]
        progress = next(e["context"] for e in rows if e["kind"] == "reading_progress"
                        and e["context"]["visit_id"] == ctx["visit_id"])
        assert progress["focus_count"] == 2 and progress["scroll_depth"] > 0.99, progress
        assert 0 < progress["viewport_coverage"] < 0.4
        short = next(e for e in rows if e["kind"] == "reading_progress"
                     and e["context"]["visit_id"] == links[1]["visit_id"])
        assert short["content"]["text"] == "" and short["context"]["article_estimate"]["han_chars"] == 600
        assert progress["dwell_ms"] > ctx["dwell_ms"]
        assert (32_000 if full else 5200) < progress["dwell_ms"] < (35_500 if full else 8600), progress
        assert all(e["privacy"]["tier"] == "shareable" and e["privacy"]["locked"] and e["privacy"]["device_bound"]
                   for e in rows if e["kind"] != "page_read")
        assert not worker.evaluate("""async () =>
          (await chrome.storage.local.get('context_hub_event_spool_v1')).context_hub_event_spool_v1?.length""")
        print("PASS", {"snapshot_ms": ctx["dwell_ms"], "foreground_ms": progress["dwell_ms"],
                       "coverage": progress["viewport_coverage"], "han": ctx["han_chars"],
                       "words": ctx["latin_words"]}, flush=True)
        if preview:
            render_preview(root, page, preview)


def mount_preview(root, page, kind="all"):
    """Take a local screenshot of the real Workbench component using only fixture records."""
    subprocess.run([
        ".venv/bin/python", "-c",
        "import json,sys; from pathlib import Path; "
        "from context_eval.workbench import create_workbench_app,_render_workbench_html; "
        "from fastapi.testclient import TestClient; root=Path(sys.argv[1]); "
        "c=TestClient(create_workbench_app(root/'data')); "
        "params={'kind':sys.argv[2]} if sys.argv[2]!='all' else {}; "
        "r=c.get('/api/channels/source/browser/events', params=params); r.raise_for_status(); "
        "(root/'rows.json').write_text(json.dumps(r.json())); "
        "(root/'ui.html').write_text(_render_workbench_html(modular=False))", str(root), kind,
    ], check=True, env={**os.environ, "HOME": str(root)}, timeout=40)
    page.set_viewport_size({"width": 1080, "height": 1080})
    page.add_init_script("window.fetch=() => new Promise(()=>{})")
    preview_url = "http://127.0.0.1/browser-fixture"
    page.route(preview_url, lambda route: route.fulfill(path=root / "ui.html", content_type="text/html"))
    page.goto(preview_url)
    data = json.loads((root / "rows.json").read_text())
    page.evaluate("""([data, kind])=>{
      STATE.rawStreamData=data; STATE.rawStreamSource='browser'; STATE.rawStreamKind=kind;
      STATE.channels={browser_breakdown:{mv3_seen:true}};
      document.body.innerHTML=renderBrowserWorkspace({source:'browser', counts:{}});
    }""", [data, kind])
    return data


def render_preview(root, page, output):
    mount_preview(root, page)
    assert page.locator(".feed-row").count() >= 12
    assert page.locator(".conn-page").evaluate("el=>el.scrollWidth <= el.clientWidth")
    assert page.locator(".feed-row").filter(has_text="个汉字").count() >= 1
    assert page.locator(".feed-row").filter(has_text="来源 · Sample author").count() >= 1
    page.screenshot(path=str(output))
    for width in (1080, 840, 630):
        page.set_viewport_size({"width": width, "height": 900})
        proof = page.locator(".browser-proof").first
        assert not proof.locator("div").is_visible()
        proof.locator("summary").click()
        assert proof.locator("div").is_visible()
        assert page.locator(".conn-scroll,.feed-row").evaluate_all(
            "rows=>rows.every(row=>row.scrollWidth <= row.clientWidth + 1)"
        )
        assert page.locator(".feed-main").evaluate_all(
            "rows=>rows.length > 0 && rows.every(row=>row.getBoundingClientRect().width > 160)"
        )
        proof.locator("summary").click()
    print("PASS Workbench sources, expandable evidence and responsive rows", flush=True)


def set_feed_capture(page, worker, enabled: bool) -> None:
    """Toggle the feed and generic observers independently through the toolbar."""
    from smoke_browser_popup import toolbar_popup

    def expected(feed):
        return {
            "enabled": True,
            "trackReading": True,
            "trackLinks": True,
            "trackFeed": feed,
            "trackObjects": not feed,
            "sidebar": False,
            "recordActivity": False,
            "minDwell": "30000",
        }

    with toolbar_popup(page, worker) as popup:
        popup.wait_for("document.querySelector('#settingsBtn')?.disabled === false")
        popup.click("#settingsBtn")
        popup.wait_for("document.querySelector('#feedSettings').getClientRects().length > 0")
        controls = json.dumps(list(expected(enabled)))
        read_form = f"""Object.fromEntries({controls}.map(key => {{
          const el = document.getElementById(key);
          return [key, key === 'minDwell' ? el.value : el.checked];
        }}))"""
        # On first open these are the defaults. Reopening must reflect the prior save.
        before = popup.evaluate(read_form)
        assert before == expected(not enabled), before
        popup.click("#trackObjects")
        popup.click("#trackFeed")
        after = popup.evaluate(read_form)
        assert after == expected(enabled), after
        popup.click("#saveBtn")
        popup.wait_for("document.querySelector('#feedback').textContent !== ''")
        receipt = popup.evaluate("document.querySelector('#feedback').textContent")
        assert receipt == "设置已保存" and popup.evaluate(
            "document.querySelector('#settingsView').hidden"
        ), receipt
        saved = worker.evaluate("""async () => {
          const key = 'context_hub_settings_v1';
          const s = (await chrome.storage.local.get(key))[key];
          return [s.trackFeed, s.trackObjects, s.enabled, s.trackReading, s.trackLinks];
        }""")
        assert saved == [enabled, not enabled, True, True, True], saved


def verify_routes(dist, profile):
    """Ambiguous navigation, background tabs, denied routes and idle/resume."""
    with browser_run(dist, profile, False) as (root, page, worker, origin, _):
        page.goto(origin + "/home")
        page.wait_for_timeout(1250)
        page.eval_on_selector("#go1", "a=>{a.target='_blank'; a.rel='noopener noreferrer'}")
        with page.expect_popup() as popup:
            page.click("#go1")
        article = popup.value
        article.bring_to_front()
        article.wait_for_timeout(1750)
        worker.evaluate("simulateIdle('idle')")
        article.wait_for_timeout(550)
        before = events(root)
        article.wait_for_timeout(3200)
        assert before == events(root)
        worker.evaluate("simulateIdle('active')")
        article.wait_for_timeout(1820)
        page.bring_to_front()
        article.wait_for_timeout(800)
        rows = events(root)
        follow, = [e["context"] for e in rows if e["kind"] == "link_follow"]
        assert follow["navigation_source"] == "opener_tab"
        assert any(e["kind"] == "feed_view"
                   and e["context"]["item_ref"] == follow["from_item"]
                   and e["provenance"]["source_id"].endswith(f"#view-{follow['view_seq']}")
                   for e in rows)
        measure, = [e["context"] for e in rows if e["kind"] == "reading_progress"
                    and e["context"]["visit_id"] == follow["visit_id"]]
        assert 2900 < measure["dwell_ms"] < 5000 and measure["focus_count"] == 2, measure
        # A denied SPA route must stop collection even when the old cards stay mounted.
        page.evaluate("history.pushState({}, '', '/messages')")
        page.wait_for_timeout(900)
        private_start = events(root)
        page.locator(".like").first.click()
        page.wait_for_timeout(1400)
        assert events(root) == private_start
        page.evaluate("history.pushState({}, '', '/home')")
        page.wait_for_timeout(1300)
        page.locator(".like").first.click()
        page.wait_for_timeout(1050)
        page.goto("about:blank")
        page.wait_for_timeout(550)
        rows = events(root)
        assert all("/messages" not in str(e) and "PRIVATE" not in str(e) for e in rows)
        reactions = [e for e in rows if e["kind"] == "feed_reaction"]
        assert len(reactions) == 1 and reactions[0]["context"]["reaction"] == "unlike"
        assert reactions[0]["context"]["visit_id"] != follow["from_visit"]
        print("PASS opener, idle, background, denied SPA route, resumed route", flush=True)
        # Only after exercising the passive flow, check opt-out via the packaged UI.
        set_feed_capture(page, worker, False)
        page.goto(origin + "/home")
        page.wait_for_timeout(1300)
        like = page.locator(".like").first
        like.click()
        assert like.get_attribute("data-testid") == "unlike"
        page.wait_for_timeout(1000)
        page.goto("about:blank")
        page.wait_for_timeout(650)
        assert events(root) == rows
        print("PASS popup defaults, independent opt-out and no full-page fallback", flush=True)

        # An inert tab or a lost Hub must not count as a successful opt-out.
        set_feed_capture(page, worker, True)
        page.goto(origin + "/home")
        page.wait_for_timeout(1300)
        page.locator(".like").first.click()
        wait_for_events(root, page, lambda items: any(
            e["kind"] == "feed_reaction" and e["context"]["reaction"] == "like"
            and e["context"]["visit_id"] != reactions[0]["context"]["visit_id"] for e in items
        ))
        print("PASS fresh toolbar save and resumed feed click", flush=True)


def offline(dist, profile):
    """Simulate an unreachable Hub. No popup, command or explicit flush."""
    with browser_run(dist, profile, False) as (root, page, worker, origin, _):
        worker.evaluate("""() => {
          self.originalFetch=fetch; self.outages=0;
          self.fetch=async (u,opts)=>{
            if (String(u).endsWith('/events/batch')) {
              self.outages++; throw new TypeError('simulated offline');
            }
            return originalFetch(u,opts);
          };
        }""")

        def pending():
            return worker.evaluate("""async () => {
              const k='context_hub_event_spool_v1';
              const batch=(await chrome.storage.local.get(k))[k] || [];
              return {ids:batch.map(e=>e.provenance.source_id),bytes:await chrome.storage.local.getBytesInUse(k),
                attempts:self.outages};
            }""")

        page.goto(origin + "/home")
        page.wait_for_timeout(1300)
        page.locator(".like").first.click()
        page.wait_for_timeout(900)
        page.evaluate("steps(100, 208)")
        other = page.context.new_page()
        other.bring_to_front()
        page.wait_for_timeout(800)
        queue = pending()
        assert not events(root), "unexpected live delivery"
        assert 100 <= len(queue["ids"]) <= 110, queue
        assert queue["bytes"] < 512_000 and 1 <= queue["attempts"] <= 4, queue
        print("offline", len(queue["ids"]), queue["bytes"], queue["attempts"], flush=True)
        worker.evaluate("() => {self.fetch = originalFetch}")
        page.bring_to_front()
        # A subsequent natural batch is enough to retry after the cooldown.
        page.evaluate("steps(60, 208)")
        wait_for_events(root, page, lambda rows: set(queue["ids"]) <= {
            e["provenance"]["source_id"] for e in rows
        })
        other.bring_to_front()
        # A drained queue can precede the last visibilitychange message.
        # Wait for the second foreground interval to close before taking the
        # immutable opt-out baseline. Keep the full-record equality check below.
        rows = wait_for_events(root, page, lambda records: any(
            r["kind"] == "reading_progress" and r["context"]["focus_count"] >= 2
            and r["context"]["boundary"] in {"blur", "hidden"} for r in records
        ) and not pending()["ids"])
        assert not pending()["ids"]
        assert len({e["provenance"]["source_id"] for e in rows}) == len(rows)
        assert all(e["privacy"]["tier"] == "shareable" and e["privacy"]["locked"]
                   and e["privacy"]["device_bound"] for e in rows)
        assert sum(e["kind"] == "feed_reaction" for e in rows) == 1
        print("recovered", Counter(e["kind"] for e in rows), flush=True)
        # Opt out while a supported page is already open.
        worker.evaluate("""async () => {
          const key='context_hub_settings_v1';
          await chrome.storage.local.set({[key]:{...(await chrome.storage.local.get(key))[key],trackFeed:false}});
        }""")
        page.bring_to_front()
        page.wait_for_timeout(1250)
        page.locator(".like").first.click()
        page.wait_for_timeout(1200)
        page.goto("about:blank")
        page.wait_for_timeout(500)
        assert events(root) == rows and not pending()["ids"]
        print("PASS offline delivery, opt-out", flush=True)


def hub_usage(pid):
    # macOS/Linux ps TIME is cumulative CPU time. Force decimal separator.
    cpu, rss = subprocess.check_output(
        ["ps", "-o", "time=,rss=", "-p", str(pid)], text=True, env={**os.environ, "LC_ALL": "C"}
    ).split()
    seconds = 0.0
    for value in cpu.split(":"):
        seconds = seconds * 60 + float(value)
    return seconds, int(rss) / 1024


def idle_check(dist, profile):
    """Cover a full MV3 alarm interval with several inactive tabs."""
    with browser_run(dist, profile, False) as (root, page, worker, origin, hub):
        tabs = [page] + [page.context.new_page() for _ in range(9)]
        for i, tab in enumerate(tabs):
            tab.goto((origin + "/home") if i % 2 else STORY)
        blank = page.context.new_page()
        monitors = []
        for tab in tabs:
            cdp = page.context.new_cdp_session(tab)
            # Playwright emulates focus for every page. Headless tabs may
            # still report visibilityState=visible even when not active.
            cdp.send("Emulation.setFocusEmulationEnabled", {"enabled": False})
            cdp.send("Performance.enable")
            monitors.append(cdp)
        blank.bring_to_front()
        blank.wait_for_timeout(2000)
        assert worker.evaluate("""async()=> {
          const ts=(await chrome.tabs.query({})).filter(t=>t.url?.startsWith('https://'));
          return ts.length===10 && ts.every(t=>!t.active && !t.discarded);
        }""")
        assert all(tab.evaluate("!document.hasFocus()") for tab in tabs)
        before = events(root)
        batches = (root / "hub.log").read_text().count("/events/batch")

        def scripts():
            return [next(m["value"] for m in session.send("Performance.getMetrics")["metrics"]
                         if m["name"] == "ScriptDuration") for session in monitors]

        cpu, _ = hub_usage(hub.pid)
        start = scripts()
        blank.wait_for_timeout(70_000)
        work = [round(1000 * (e - b), 3) for b, e in zip(start, scripts(), strict=True)]
        writes = (root / "hub.log").read_text().count("/events/batch") - batches
        assert not writes and before == events(root)
        print(json.dumps({"idle_tabs": len(tabs), "seconds": 70, "posts": writes,
                          "script_ms_per_target": work, "hub_cpu_ms": round(1000 * (hub_usage(hub.pid)[0] - cpu))}))


def benchmark(dist, profile, name, count, full, passes=1):
    """Use a fresh isolated profile for every pair. No page instrumentation in the bundle."""
    with browser_run(dist, profile, not full) as (root, page, worker, origin, hub):
        print("measuring", name, page.context.browser.version, flush=True)
        browser = page.context.browser.new_browser_cdp_session()
        renderer = page.context.new_cdp_session(page)
        renderer.send("Performance.enable")

        def cpu():
            return {p["id"]: p["cpuTime"] for p in browser.send("SystemInfo.getProcessInfo")["processInfo"]}

        def stats():
            return {m["name"]: m["value"] for m in renderer.send("Performance.getMetrics")["metrics"]}

        def batches():
            return (root / "hub.log").read_text().count("/events/batch")

        def measure(phase, action, *, run=None):
            renderer.send("HeapProfiler.collectGarbage")
            n = batches()
            before = stats()
            cpus = cpu()
            h, rss = hub_usage(hub.pid)
            start = time.perf_counter()
            action()
            elapsed = time.perf_counter() - start
            after = stats()
            used = sum(max(0, v - cpus.get(k, 0)) for k, v in cpu().items())
            he, rsse = hub_usage(hub.pid)
            renderer.send("HeapProfiler.collectGarbage")
            end = stats()
            report = {
                "build": name, "phase": phase, "seconds": round(elapsed, 3),
                "renderer_task_ms": round(1000 * (after["TaskDuration"] - before["TaskDuration"]), 1),
                "renderer_script_ms": round(1000 * (after["ScriptDuration"] - before["ScriptDuration"]), 1),
                "heap_after_gc_mib": round(end["JSHeapUsedSize"] / 2**20, 3),
                "heap_growth_mib": round((end["JSHeapUsedSize"] - before["JSHeapUsedSize"]) / 2**20, 3),
                "node_growth": end["Nodes"] - before["Nodes"],
                "browser_core_pct": round(100 * used / elapsed, 3),
                "hub_cpu_ms": round((he - h) * 1000),
                "hub_rss_delta_mib": round(rsse - rss, 2),
                "total_core_pct": round(100 * (used + he - h) / elapsed, 3),
                "posts": batches() - n,
            }
            if run is not None:
                report.update({"pass": run, "nodes_after_gc": end["Nodes"], "hub_rss_mib": round(rsse, 2)})
            print(json.dumps(report), flush=True)
            return report

        page.goto(STORY)
        page.wait_for_timeout(500)

        def read():
            page.evaluate("scrollBy(0, 600)")
            page.wait_for_timeout(31_000 if full else 4100)

        measure("article", read)
        assert any(e["kind"] == "page_read" for e in events(root))
        if name == "feed_off":
            worker.evaluate("""async () => {
              const k='context_hub_settings_v1';
              await chrome.storage.local.set({[k]:{...(await chrome.storage.local.get(k))[k],trackFeed:false}});
            }""")
        # A fixed 24-card DOM is used for both the fast and normal pass.
        page.goto(origin + "/home")
        page.wait_for_timeout(1100)
        measure("fast", lambda: page.evaluate("steps(300, 16)"))
        page.wait_for_timeout(2000)
        fast = events(root)
        if name == "candidate":
            assert sum(e["kind"] == "feed_view" for e in fast) <= 5, "fleeting views retained"
        for index in range(passes):
            measure("timeline", lambda: page.evaluate("n=>steps(n, 215)", count), run=index + 1)
        page.wait_for_timeout(1750)
        other = page.context.new_page()
        other.bring_to_front()
        page.wait_for_timeout(1400)
        idle = measure("hidden", lambda: page.wait_for_timeout(7100))
        rows = events(root)
        assert not idle["posts"], "hidden content generated an HTTP write"
        counts = Counter(e["kind"] for e in rows)
        if name == "feed_off":
            assert not counts["feed_view"] and not counts["feed_reaction"]
        if name == "candidate":
            assert count * passes - 5 <= counts["feed_view"] <= count * passes + 12, counts
            assert counts["page_read"] == 1
            assert "PRIVATE" not in str(rows)
            assert not worker.evaluate("""async () =>
              (await chrome.storage.local.get('context_hub_event_spool_v1')).context_hub_event_spool_v1?.length""")
        with sqlite3.connect(root / "data" / "hub.sqlite3") as conn:
            db_bytes = conn.execute("pragma page_count").fetchone()[0] * conn.execute("pragma page_size").fetchone()[0]
            links = conn.execute("select count(*) from links").fetchone()[0]
        print(json.dumps({
            "build": name, "records": counts, "links": links, "batches": batches(), "db_bytes": db_bytes,
            "l0_bytes": sum(f.stat().st_size for f in (root / "data" / "raw").rglob("*") if f.is_file()),
            "hub_rss_mib": hub_usage(hub.pid)[1],
        }), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, default=os.environ.get("RAW_MEMORY_FEED_PROFILE"))
    parser.add_argument("--dist", type=Path, default=Path("extensions/browser/dist"))
    parser.add_argument("--baseline", type=Path, help="A previous dist to run the same workload against")
    parser.add_argument("--bench", action="store_true")
    parser.add_argument("--feed-off", action="store_true", help="Add a same-build control with feed capture disabled")
    parser.add_argument("--idle", action="store_true", help="Measure ten inactive tabs over 70 seconds")
    parser.add_argument("--preview", type=Path, help="Save the fixture Workbench view as a PNG")
    parser.add_argument("--routes", action="store_true", help="Exercise opener tabs, SPA changes and idle")
    parser.add_argument("--offline", action="store_true", help="Simulate an outage and verify automatic recovery")
    parser.add_argument("--full", action="store_true", help="Use the shipping 30 s article gate")
    parser.add_argument("--steps", type=int, default=80, help="Cards replaced in the normal pass")
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--passes", type=int, default=1,
                        help="Repeat the timeline in one tab to check memory growth")
    args = parser.parse_args()
    if min(args.passes, args.runs, args.steps) <= 0:
        parser.error("Pass positive values for --runs, --passes and --steps.")
    if not args.profile:
        parser.error("Pass --profile or set RAW_MEMORY_FEED_PROFILE.")
    if args.idle:
        idle_check(args.dist, args.profile)
    elif args.routes:
        verify_routes(args.dist, args.profile)
    elif args.offline:
        offline(args.dist, args.profile)
    elif args.bench:
        paths = [(args.baseline, "baseline"), (args.dist, "candidate")]
        if args.feed_off:
            paths.insert(0, (args.dist, "feed_off"))
        for i in range(args.runs):
            for path, label in paths[::1 if not i % 2 else -1]:
                if path:
                    benchmark(path, args.profile, label, args.steps, args.full, args.passes)
    else:
        verify(args.dist, args.profile, args.full, args.preview)
