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
from context_hub.models import now_ms
sys.path.insert(0,"scripts")
from bench_browser_context_quality import visit
from fastapi.testclient import TestClient
p=Path(sys.argv[1])
client=TestClient(create_workbench_app(p/'data'))
base='/api/channels/browser/objects'
def get(s):
    response=client.get(base+s)
    response.raise_for_status()
    return response.json()
store=HubStore(p/'data')
start=now_ms()-60_000
store.ingest_batch([visit(i,i,start+i*15_000,title) for i,title in enumerate(
    ["请稍候...", "请稍候...", "请稍候...", "潮间带地形图鉴"])])
data=get('')
assert len(data['items'])==3 and data['quality']['hidden_objects']>=3
assert data['quality']['title_only_objects']==1 and not get('?q=请稍候')['items']
assert all(it['title'] and '请稍候' not in it['title'] for it in data['items'])
raw=client.get('/api/channels/source/browser/events').json()
assert sum(r['title']=='请稍候...' for r in raw['items'])==3
titles=get('?q=地形图鉴')
assert [r['quality']['level'] for r in titles['items']]==['title_only']
(p/'fixtures.json').write_text(json.dumps(dict(raw=raw,titles=titles),ensure_ascii=False))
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
    # Exercise the real cold start and handlers with the HTTP responses
    # from this temporary store. Never contact the machine's live service.
    fixtures = json.loads((root / "fixtures.json").read_text())
    url = "http://127.0.0.1/context-fixture"
    page.route(url, lambda r: r.fulfill(content_type="text/html", path=root / "ui.html"))
    page.add_init_script("""(() => {
      const data = """ + json.dumps({**data, **fixtures}) + """;
      window.rawRequests = 0;
      window.fetch = async path => {
        const u = new URL(path, location.href);
        let body;
        if (u.pathname === '/api/channels/status') {
          body = {channels:[{source:'browser',counts:{},collector_name:'browser_history'}],
                  browser_breakdown:{mv3_seen:true}};
        } else if (u.pathname === '/api/channels/browser/objects') {
          body = u.searchParams.get('q')==='地形图鉴' ? data.titles : data.list;
        } else if (u.pathname === '/api/channels/browser/objects/'+data.detail.item.id) {
          body = data.detail;
        } else if (u.pathname === '/api/channels/source/browser/events') {
          window.rawRequests++;
          body = data.raw;
        } else return new Promise(()=>{});
        return new Response(JSON.stringify(body),{headers:{'Content-Type':'application/json'}});
      };
    })()""")
    out.mkdir(exist_ok=True, parents=True)
    (out / "context.json").write_text((root / "context.json").read_text())
    page.set_viewport_size({"width": 1190, "height": 960})
    page.goto(url + "#channels/browser")
    page.locator(".browser-object").first.wait_for()
    assert page.evaluate("window.rawRequests") == 0
    assert page.locator(".browser-object").count() == 3
    assert "请稍候" not in page.locator(".browser-objects").inner_text()
    page.locator(".bo-note summary").click()
    page.screenshot(path=str(out / "objects.png"))
    page.locator("#browserObjectQuery").fill("地形图鉴")
    page.locator("#browserObjectQuery").press("Enter")
    page.locator(".browser-object").filter(has_text="潮间带地形图鉴").wait_for()
    assert "仅标题" in page.locator(".browser-object").inner_text()
    page.screenshot(path=str(out / "search.png"))
    page.locator('[data-ch-action="browser-raw"]').click()
    noise = page.locator("#tab-channels .feed-row").filter(has_text="请稍候...")
    noise.first.wait_for()
    assert noise.count() == 3
    noise.first.scroll_into_view_if_needed()
    page.screenshot(path=str(out / "raw.png"))
    page.locator('[data-ch-action="browser-objects"]').click()
    card = page.locator(".browser-object").filter(has_text="退潮后")
    assert "已收藏" in card.inner_text() and "未点赞" in card.inner_text()
    card.locator('[data-ch-action="browser-object-detail"]').click()
    page.locator(".browser-object-details li").first.wait_for()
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
