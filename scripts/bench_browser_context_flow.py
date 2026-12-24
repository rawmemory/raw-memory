"""Offline MV3 -> Hub -> owner content view, including revisit and undo.

Run from repo root with a Python containing Playwright. No browser profile,
live site, personal Hub, or external network required.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import tempfile
from pathlib import Path

from bench_browser_attention import browser_run
from bench_browser_objects import enable

PAGE = "https://field.example.org/stream"
FIXTURE = """<!DOCTYPE html><html lang="zh"><meta charset="utf-8"><title>观察日记</title>
<main role=feed>
<article><span rel=author>海岸观察组</span>
<h2><a rel=bookmark href="/posts/12">退潮后，岩池里留下了什么？</a></h2>
<time itemprop=datePublished datetime="2024-09-01T09:30:00+08:00">九月</time>
<p>潮水退去后，海星留在阴凉一侧，寄居蟹沿着水洼边缘移动。</p>
<button id="star" aria-pressed="false">点赞</button><button id="keep" aria-pressed="false">收藏</button>
<section role="comment" data-comment-id="27"><span rel=author>随队记录员</span>
<p>早上七点的那一组照片，能看到小螃蟹躲在石缝里。</p>
<button id="vote" aria-pressed="false">赞同</button></section></article>
<article><span rel=author>野外笔记</span><h2><a rel=bookmark href="/posts/15">如何辨认候鸟的飞行路线</a></h2>
<p>沿河口设置三个观察点，记录鸟群经过的方向和时间。</p>
<button id="other" aria-pressed="false">点赞</button>
<button id="rollback" aria-pressed="false">收藏</button></article>
</main>
<script>
for (const el of document.querySelectorAll('button')){
  const key=el.id;
  el.ariaPressed=sessionStorage.getItem(key)||'false';
  el.onclick=()=>{
    el.ariaPressed=String(el.ariaPressed!=='true');
    if(key==='rollback') setTimeout(()=>el.ariaPressed='false',180);
    else sessionStorage.setItem(key,el.ariaPressed);
  };
}
</script></html>"""


def capture(page):
    page.route(PAGE, lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=FIXTURE))
    page.goto(PAGE)
    page.wait_for_timeout(950)
    for button in ("star", "keep", "other", "rollback", "vote"):
        page.locator("#" + button).click()
        page.wait_for_timeout(1400)
    page.reload()
    page.wait_for_timeout(950)
    page.locator("#star").click()
    page.wait_for_timeout(1550)
    page.goto("about:blank")
    page.wait_for_timeout(750)


def verify(root, page, out):
    # Run the same Workbench HTTP handlers used by the desktop, without a
    # persistent daemon. Only offline fixture evidence is passed to the UI.
    subprocess.run([".venv/bin/python", "-c", """
from pathlib import Path
import json,sys
from context_eval.workbench import create_workbench_app,_render_workbench_html
from context_hub.store import HubStore
from fastapi.testclient import TestClient
p=Path(sys.argv[1])
client=TestClient(create_workbench_app(p/'data'))
base='/api/channels/browser/objects'
def get(s):
    response=client.get(base+s)
    response.raise_for_status()
    return response.json()
data=get('')
post,=get('?state=saved')['items']
assert post['relationship']['liked']['value'] is False
assert post['relationship']['saved']['value'] is True
assert post['title']=='退潮后，岩池里留下了什么？' and post['author']=='海岸观察组'
assert post['published_at_ms'] and '小螃蟹' not in post['text']
assert post['attention']['visits']==2 and post['attention']['visible_ms']>7000
assert get('?state=saved&action=like')['items']==[post]
assert not get('?state=liked&q=退潮')['items']
assert len(get('?action=like')['items'])==2
other,=get('?state=liked')['items']
assert other['relationship']['saved']['value'] is None
assert other['last_action']['evidence']=='rolled_back'
comment,=get('?state=upvoted')['items']
assert comment['type']=='comment' and '小螃蟹' in comment['text']
detail=get('/'+post['id'])
assert [h['action'] for h in detail['history'] if h['action']]==['unlike','save','like']
assert all(h['evidence_id'] for h in detail['history'])
assert not HubStore(p/'data').list_raw(agent=True)
(p/'context.json').write_text(json.dumps({'list':data,'detail':detail},ensure_ascii=False,indent=2))
(p/'ui.html').write_text(_render_workbench_html(modular=False))
""", str(root)], check=True, env={**os.environ, "HOME": str(root), "CFFIXED_USER_HOME": str(root)}, timeout=35)
    data = json.loads((root / "context.json").read_text())
    page.add_init_script("window.fetch=() => new Promise(()=>{})")
    url = "http://127.0.0.1/context-fixture"
    page.route(url, lambda r: r.fulfill(content_type="text/html", path=root / "ui.html"))
    page.goto(url)
    out.mkdir(exist_ok=True, parents=True)
    (out / "context.json").write_text((root / "context.json").read_text())
    page.set_viewport_size({"width": 1070, "height": 990})
    page.evaluate("""data=>{
      STATE.channels={browser_breakdown:{mv3_seen:true}};
      STATE.browserObjects={data:data.list,filters:{days:0,sort:'recent'}};
      document.body.innerHTML=renderBrowserWorkspace({source:'browser',counts:{}});
    }""", data)
    card = page.locator(".browser-object").filter(has_text="退潮后")
    assert "已收藏" in card.inner_text() and "未点赞" in card.inner_text()
    page.screenshot(path=str(out / "objects.png"))
    page.evaluate("""detail=>{
      STATE.browserObjects.detail=detail;
      document.body.innerHTML=renderBrowserWorkspace({source:'browser',counts:{}});
      const el=document.querySelector('.browser-object-details').closest('article');
      el.scrollIntoView({block:'nearest'});
    }""", data["detail"])
    assert page.locator(".browser-object-details li").count() == len(data["detail"]["history"])
    page.screenshot(path=str(out / "history.png"))
    for width in (630, 840, 1120):
        page.set_viewport_size({"width": width, "height": 970})
        assert page.locator(".browser-object,.browser-objects").evaluate_all(
            "els=>els.length && els.every(el=>el.scrollWidth<=el.clientWidth+1)")
    print("PASS browser object / comment / rollback / revisit / private data / owner UI")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, default=Path("extensions/browser/dist"))
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="object-check-") as tmp:
        profile = Path(tmp) / "observer.json"
        profile.write_text(json.dumps({"hosts": ["unused.example.org"]}))
        profile.with_name("fixture.html").write_text("<html></html>")
        with browser_run(args.dist, profile, False) as (root, page, worker, _, _):
            enable(worker)
            capture(page)
            verify(root, page, args.out)


if __name__ == "__main__":
    main()
