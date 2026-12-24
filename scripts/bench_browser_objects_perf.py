"""Offline paired overhead check for generic MV3 object tracking.

Run from the repo root with Playwright and Chromium installed. For example,
python3 scripts/bench_browser_objects_perf.py --baseline /tmp/old-dist --passes 2
prints JSON lines for identical scrolling, virtual card churn and inactive tabs.
Each build gets a disposable user profile and Hub. A core at capacity is 100%.
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import time
from collections import Counter
from pathlib import Path

from bench_browser_attention import browser_run, events, hub_usage

ORIGIN = "https://objects.example.org"
# Same fixed-size DOM across passes. Scrolling exposes mounted articles. Churn
# replaces the bodies and identities of visible nodes, without growing the list.
HTML = """<!doctype html><meta charset=utf-8><title>Offline card performance</title>
<style>
body{margin:0}main{width:680px;margin:auto}
article{box-sizing:border-box;height:180px;border-bottom:1px solid silver;padding:8px}
h2{margin:0}p{line-height:1.4}
</style>
<main role="feed"></main>
<script>
const feed = document.querySelector('main');
let id = 0, position = 0, direction = 1;
function fill(node) {
  const n = ++id;
  node.dataset.postId = String(n);
  node.innerHTML = '<h2><a rel="bookmark" href="/entry/' + n + '">Article ' + n + '</a></h2>' +
    '<span rel="author">Fixture</span><p>' +
    'A local article for testing. 仅供离线滚动测试。'.repeat(4) + '</p>' +
    '<button aria-label="Like" aria-pressed="false">Like</button>';
}
for (let i=0;i<96;i++) fill(feed.appendChild(document.createElement('article')));
async function exercise({steps, churn}) {
  for (let i=0;i<steps;i++) {
    if (churn) {
      fill(feed.children[position + i%4]);
    } else {
      if (position === 91) direction = -1;
      if (position === 0) direction = 1;
      position += direction;
      scrollTo(0, position*180);
    }
    await new Promise(done => setTimeout(done, churn ? 16 : 250));
  }
}
</script>"""


def hub_stats(pid):
    cpu, rss = hub_usage(pid)
    # Linux ps TIME may report only whole seconds. Prefer per-process ticks.
    stat = Path(f"/proc/{pid}/stat")
    if stat.is_file() and hasattr(os, "sysconf"):
        fields = stat.read_text().rsplit(")", 1)[1].split()
        cpu = (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
    return cpu, rss


def benchmark(dist, profile, args, name, run):
    enabled = name == "candidate" or args.baseline_enabled
    with browser_run(dist, profile, False) as (root, page, worker, _, hub):
        context = page.context
        context.route(ORIGIN + "/**", lambda route: route.fulfill(content_type="text/html", body=HTML))
        worker.evaluate("""async enabled => {
          const key='context_hub_settings_v1';
          await chrome.storage.local.set({[key]:{
            ...(await chrome.storage.local.get(key))[key], trackObjects:enabled
          }});
        }""", enabled)
        browser = context.browser.new_browser_cdp_session()

        def report(**values):
            print(json.dumps({"build": name, "run": run, **values}), flush=True)

        def cpu():
            return {p["id"]: p["cpuTime"] for p in browser.send("SystemInfo.getProcessInfo")["processInfo"]}

        def batches():
            return (root / "hub.log").read_text().count("/events/batch")

        def mount(tab, i):
            tab.goto(f"{ORIGIN}/collection/{i}")
            assert tab.locator("article").count() == 96
            cdp = context.new_cdp_session(tab)
            cdp.send("Performance.enable")
            return cdp

        def measure(phase, monitors, action, **extra):
            def stats():
                return [{m["name"]: m["value"] for m in cdp.send("Performance.getMetrics")["metrics"]}
                        for cdp in monitors]

            def collect():
                for cdp in monitors:
                    cdp.send("HeapProfiler.collectGarbage")
                return stats()

            before = collect()
            start_posts, start_cpu = batches(), cpu()
            h, rss = hub_stats(hub.pid)
            start = time.perf_counter()
            action()
            elapsed = time.perf_counter() - start
            after = stats()
            used = sum(max(0, value - start_cpu.get(pid, 0)) for pid, value in cpu().items())
            he, rsse = hub_stats(hub.pid)
            writes = batches() - start_posts
            end = collect()
            scripts = [round(1000 * (b["ScriptDuration"] - a["ScriptDuration"]), 3)
                       for a, b in zip(before, after, strict=True)]
            # Idle targets can share a renderer. Keep per-target readings separate.
            if phase == "idle":
                extra.update(script_ms_per_target=scripts)
            else:
                extra.update(
                    renderer_task_ms=round(1000 * (after[0]["TaskDuration"] - before[0]["TaskDuration"]), 3),
                    renderer_script_ms=scripts[0],
                    heap_after_gc_mib=round(end[0]["JSHeapUsedSize"] / 2**20, 3),
                    heap_growth_mib=round((end[0]["JSHeapUsedSize"] - before[0]["JSHeapUsedSize"]) / 2**20, 3),
                    nodes_after_gc=end[0]["Nodes"],
                    node_growth=end[0]["Nodes"] - before[0]["Nodes"],
                )
            report(phase=phase, seconds=round(elapsed, 3), posts=writes, browser_cpu_ms=round(1000 * used, 2),
                   browser_core_pct=round(100 * used / elapsed, 3), hub_cpu_ms=round(1000 * (he - h), 2),
                   hub_rss_delta_mib=round(rsse - rss, 2), total_core_pct=round(100 * (used + he - h) / elapsed, 3),
                   **extra)
            return writes

        report(phase="setup", chromium=context.browser.version, trackObjects=enabled, mounted_articles=96,
               steps=args.steps, churn_steps=args.churn_steps, passes=args.passes, tabs=args.tabs)
        renderer = mount(page, 0)
        page.bring_to_front()
        page.wait_for_timeout(1600)
        for index in range(args.passes):
            for phase, count in (("scroll", args.steps), ("churn", args.churn_steps)):
                def exercise(phase=phase, count=count):
                    page.evaluate("options => exercise(options)", {"steps": count, "churn": phase == "churn"})
                    page.wait_for_timeout(1200)
                measure(phase, [renderer], exercise, **{"pass": index + 1, "steps": count})

        tabs, monitors = [page], [renderer]
        for i in range(1, args.tabs):
            tabs.append(context.new_page())
            monitors.append(mount(tabs[-1], i))
        blank = context.new_page()
        for cdp in monitors:
            cdp.send("Emulation.setFocusEmulationEnabled", {"enabled": False})
        blank.bring_to_front()
        blank.wait_for_timeout(2000)
        assert worker.evaluate("""async n => {
          const ts=(await chrome.tabs.query({})).filter(t=>t.url?.startsWith('https://objects.example.org/'));
          return ts.length === n && ts.every(t=>!t.active && !t.discarded);
        }""", len(tabs))
        assert all(tab.evaluate("!document.hasFocus()") for tab in tabs)
        assert not worker.evaluate("""async () =>
          (await chrome.storage.local.get('context_hub_event_spool_v1')).context_hub_event_spool_v1?.length""")
        before = events(root)
        writes = measure("idle", monitors, lambda: blank.wait_for_timeout(args.idle_seconds * 1000), tabs=len(tabs))
        rows = events(root)
        assert not writes and before == rows, "inactive tabs generated new records or HTTP deliveries"
        counts = Counter(row["kind"] for row in rows)
        report(phase="summary", records=counts, batches=batches(), hub_rss_mib=round(hub_stats(hub.pid)[1], 2),
               l0_bytes=sum(f.stat().st_size for f in (root / "data" / "raw").rglob("*") if f.is_file()))
        assert bool(counts["object_view"]) == enabled, counts
        assert not counts["object_action"], "no control was clicked"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, default=Path("extensions/browser/dist"))
    parser.add_argument("--baseline", type=Path, help="Previous dist, measured with object tracking disabled")
    parser.add_argument("--baseline-enabled", action="store_true",
                        help="Enable generic observation in both builds for a direct upgrade comparison")
    parser.add_argument("--profile", type=Path, default=os.environ.get("RAW_MEMORY_FEED_PROFILE"),
                        help="Optional community observer.json for the shared harness, never a user data directory")
    parser.add_argument("--passes", type=int, default=1, help="Repeat both phases without reloading the tab")
    parser.add_argument("--runs", type=int, default=1, help="Fresh paired sessions, swapping order on each run")
    parser.add_argument("--steps", type=int, default=32, help="Scroll one mounted card every 250 ms")
    parser.add_argument("--churn-steps", type=int, default=300, help="Replace one visible card every 16 ms")
    parser.add_argument("--tabs", type=int, default=10, help="Inactive article tabs")
    parser.add_argument("--idle-seconds", type=int, default=7, help="Use 70 to include a full MV3 alarm interval")
    args = parser.parse_args()
    if min(args.passes, args.runs, args.steps, args.churn_steps, args.tabs, args.idle_seconds) <= 0:
        parser.error("Counts and idle duration must be positive")
    with tempfile.TemporaryDirectory(prefix="objects-perf-") as work:
        # browser_run expects a fixture pair even for a build with no site recipe.
        profile = args.profile
        if not profile:
            profile = Path(work) / "observer.json"
            profile.write_text(json.dumps({"hosts": ["objects.example.org"]}))
            profile.with_name("fixture.html").write_text(HTML)
        paths = [(args.baseline, "baseline"), (args.dist, "candidate")]
        for i in range(args.runs):
            for path, label in paths[::1 if not i % 2 else -1]:
                if path:
                    benchmark(path, profile, args, label, i + 1)


if __name__ == "__main__":
    main()
