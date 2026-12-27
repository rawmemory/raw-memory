"""Offline end-to-end behavior acceptance for the generic MV3 observer."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
from pathlib import Path

from bench_browser_attention import browser_run, events, mount_preview, wait_for_events

CASES = Path(__file__).parent / "fixtures" / "browser_objects"


def enable(worker, on=True):
    worker.evaluate("""async enabled => {
        const k = 'context_hub_settings_v1';
        await chrome.storage.local.set({[k]:{...(await chrome.storage.local.get(k))[k],
            trackObjects: enabled, sidebarEnabled:false}});
    }""", on)


def joined(rows, action):
    ctx = action["context"]
    source = f"mv3:{ctx['visit_id']}#object-{ctx['view_seq']}"
    return next((r for r in rows if r["provenance"]["source_id"] == source and
                 r["context"]["item_ref"] == ctx["item_ref"] and r["kind"] == "object_view"), None)


def blind(root, page):
    digest = hashlib.sha256()
    for file in sorted(CASES.iterdir()):
        if file.is_file():
            digest.update(file.read_bytes())
    cases = json.loads((CASES / "cases.json").read_text())
    results = []
    for i, case in enumerate(cases):
        url = f"https://sample{i}.example.org/explore"
        page.route(url, lambda route, request, f=case["file"]: route.fulfill(path=CASES / f, content_type="text/html; charset=utf-8"))
        page.goto(url)
        page.wait_for_timeout(950)
        for step in case["steps"]:
            before = {r["id"] for r in events(root)}
            page.locator(step["click"]).click(timeout=4000)
            page.wait_for_timeout(max(1650, step.get("wait", 0)))
            rows = events(root)
            actions = [r for r in rows if r["kind"] == "object_action" and r["id"] not in before]
            got = []
            for r in actions:
                ctx = r["context"]
                item = joined(rows, r)
                got.append({"action": ctx["reaction"], "evidence": ctx["reaction_evidence"],
                            "object": item["content"]["text"] if item else None})
            ok = (not got if not step["action"] else len(got) == 1 and got[0]["action"] == step["action"]
                  and got[0]["evidence"] == step["evidence"] and
                  (not step["object"] or step["object"] in (got[0]["object"] or "")))
            result = {"case": case["name"], "step": step, "actual": got, "pass": ok}
            print(json.dumps(result, ensure_ascii=False), flush=True)
            results.append(result)
    return {"sha256": digest.hexdigest(), "passed": sum(r["pass"] for r in results),
            "total": len(results), "details": results}


def extra(root, page, worker):
    origin = "https://extra.example.org"
    public = """<!doctype html><meta charset=utf-8><main role=feed><article>
        <h2><a id=go rel=bookmark href="/entry/12">沿着河岸的徒步路线</a></h2>
        <p>出发前先确认潮汐时间。</p><button id=like aria-pressed=false
        onclick="this.setAttribute('aria-pressed','true')">点赞</button>
        <form><textarea>UNSENT_PRIVATE_DRAFT</textarea></form></article></main>"""
    video = """<!doctype html><meta charset=utf-8>
        <video width=560 height=320 muted playsinline title="测试短片 · 海岸线"></video>"""
    for path, html in (("/inbox", public), ("/read", public), ("/disabled", public),
                       ("/entry/12", "<p>Opened</p>"), ("/watch", video)):
        page.route(origin + path, lambda route, request, src=html:
                   route.fulfill(content_type="text/html; charset=utf-8", body=src))
    page.goto(origin + "/inbox")
    page.wait_for_timeout(950)
    page.locator("#like").click()
    page.wait_for_timeout(1500)
    page.goto(origin + "/read")
    page.wait_for_timeout(950)
    page.evaluate("document.querySelector('#like').click()")  # scripted click must be ignored
    page.wait_for_timeout(1450)
    page.locator("#go").click()
    rows = wait_for_events(root, page, lambda rs: any(r["kind"] == "link_follow" for r in rs))
    follow = next(r for r in rows if r["kind"] == "link_follow")
    ctx = follow["context"]
    source = f"mv3:{ctx['from_visit']}#object-{ctx['view_seq']}"
    assert any(r["provenance"]["source_id"] == source and r["context"]["item_ref"] == ctx["from_item"]
               and "徒步路线" in r["content"]["text"] for r in rows)
    # Private hash navigation and a recycled button can share one document.
    page.goto(origin + "/read")
    page.wait_for_timeout(950)
    page.evaluate("""()=>{
        location.hash='inbox';
        document.querySelector('h2').textContent='PRIVATE_PANEL';
    }""")
    page.wait_for_timeout(950)
    page.locator("#like").click()
    page.wait_for_timeout(1400)
    page.goto(origin + "/watch")
    # Record a short local video-only test pattern. There is no audio track or remote media.
    elapsed = page.evaluate("""async () => {
        const canvas=document.createElement('canvas'); canvas.width=96; canvas.height=54;
        const ctx=canvas.getContext('2d'), chunks=[], stream=canvas.captureStream(24);
        const recorder=new MediaRecorder(stream, {mimeType:'video/webm;codecs=vp8'});
        recorder.ondataavailable=e=>chunks.push(e.data);
        const done=new Promise(resolve=>recorder.onstop=resolve);
        recorder.start();
        for(let i=0;i<48;i++) {
          ctx.fillStyle=i%2?'#426789':'#4a8495';ctx.fillRect(0,0,96,54);
          await new Promise(r=>setTimeout(r,50));
        }
        recorder.stop();await done;stream.getTracks().forEach(t=>t.stop());
        const v=document.querySelector('video');
        v.src=URL.createObjectURL(new Blob(chunks,{type:'video/webm'}));
        v.playbackRate=1.5;await v.play();
        const start=performance.now();
        await new Promise(r=>setTimeout(r,1080));v.pause();
        const wall=performance.now()-start;
        const media=v.currentTime*1000;URL.revokeObjectURL(v.src);
        await new Promise(r=>setTimeout(r,120)); // let pause reach capture listeners
        return {wall,media};
    }""")
    page.goto("about:blank")
    rows = wait_for_events(root, page, lambda rs: any(r["kind"] == "media_progress" for r in rs))
    segments = [r for r in rows if r["kind"] == "media_progress"]
    assert all("海岸线" in joined(rows, r)["content"]["text"] for r in segments)
    wall = sum(r["context"]["playback_ms"] for r in segments)
    media = sum(r["context"]["played_ms"] for r in segments)
    assert abs(wall - elapsed["wall"]) < 150, (wall, elapsed)
    assert abs(media - elapsed["media"]) < 220 and media > 1.2 * wall, (media, elapsed)
    enable(worker, False)
    page.goto(origin + "/disabled")
    page.wait_for_timeout(900)
    page.locator("#like").click()
    page.wait_for_timeout(1500)
    page.goto("about:blank")
    page.wait_for_timeout(650)
    local = [r for r in events(root) if r["kind"] in ("object_action", "object_view", "media_progress")]
    assert all(r["privacy"]["tier"] == "shareable" and r["privacy"]["locked"]
               and r["privacy"]["device_bound"] for r in local)
    assert not any(r["content"]["url"].endswith(("/disabled", "/inbox")) or
                   (r["kind"] == "object_action" and origin in r["content"]["url"]) for r in local)
    for secret in ("PRIVATE_PANEL", "UNSENT_PRIVATE_DRAFT", "Private unsent draft", "Current password", "blob:"):
        assert secret not in json.dumps(local)
    return {"measured_ms": {"wall": wall, "media": media},
            "reference_ms": elapsed, "link_join": True, "disabled": True, "private": True,
            "scripted_click_ignored": True, "device_bound": True}


def preview(root, page, output):
    data = mount_preview(root, page, "object_action")
    assert len(data["items"]) == 14
    assert all(row.get("local_visit", {}).get("item") for row in data["items"])
    rows = page.locator(".feed-row")
    assert rows.count() == 14
    assert not rows.locator("[data-ch-action=promote-raw]").count()
    for label, count in (("页面显示", 11), ("结果未确认", 2), ("页面恢复原状", 1)):
        assert rows.filter(has_text=label).count() == count, label
    assert rows.filter(has_text="山谷晨雾").count() == 4
    assert not rows.filter(has_text="山谷晨雾 山谷晨雾").count()
    assert rows.filter(has_text="Clay pots").count() == 3
    assert rows.filter(has_text="Growing winter herbs").count() == 1
    for width in (630, 840, 1150):
        page.set_viewport_size({"width": width, "height": 1030})
        assert rows.evaluate_all("rows=>rows.every(row=>row.scrollWidth <= row.clientWidth+1)")
    page.screenshot(path=str(output))
    rows.last.scroll_into_view_if_needed()
    page.screenshot(path=str(output.with_name(output.stem + "-feed.png")))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, default=Path("extensions/browser/dist"))
    parser.add_argument("--profile", type=Path, default=os.environ.get("RAW_MEMORY_FEED_PROFILE"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--preview", type=Path)
    parser.add_argument("--extras-only", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="object-profile-") as work:
        profile = args.profile
        if not profile:
            profile = Path(work) / "observer.json"
            profile.write_text(json.dumps({"hosts": ["unused.example.org"]}))
            profile.with_name("fixture.html").write_text("<html></html>")
        with browser_run(args.dist, profile, False) as (root, page, worker, _, _):
            enable(worker)
            page.set_viewport_size({"width": 1100, "height": 800})
            result = {} if args.extras_only else blind(root, page)
            result["checks"] = extra(root, page, worker)
            args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2))
            print(result["checks"])
            if not args.extras_only:
                print(result["passed"], "/", result["total"])
                assert result["passed"] == result["total"]
                if args.preview:
                    preview(root, page, args.preview)


if __name__ == "__main__":
    main()
