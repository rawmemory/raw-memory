"""Exercise several compiled feed recipes in one offline Chromium + temporary Hub.

Supply RAW_MEMORY_FEED_PROFILES as at build time, or --profiles path... .
Each adjacent fixture.html carries a synthetic navigation plan in #fixture.
Fixtures without this interface have their own bench_browser_attention suite.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

from bench_browser_attention import browser_run, events, wait_for_events


def cases(profiles):
    plans = []
    for profile in profiles:
        fixture = profile.with_name("fixture.html").read_text(encoding="utf-8")
        metadata = re.search(r'<script type="application/json" id="fixture">(.*?)</script>', fixture, re.S)
        if not metadata:
            continue
        recipe = json.loads(profile.read_text(encoding="utf-8"))
        host = recipe["hosts"][0]
        assert re.fullmatch("[a-z0-9.-]+", host)
        plan = json.loads(metadata[1])
        assert plan["action"] in ("like", "upvote")
        assert plan["blocked"].split("/")[1] in recipe["exclude"]
        assert len(plan["cards"]) == 3
        plans.append(("https://" + host, profile, fixture, plan))
    if len({origin for origin, *_ in plans}) < 2:
        raise ValueError("Need two distinct profiles with offline #fixture plans")
    return plans


def workbench(root):
    """Exercise desktop handlers with the same temporary store the worker reached."""
    result = subprocess.run([".venv/bin/python", "-c", """
import json,sys
from pathlib import Path
from fastapi.testclient import TestClient
from context_eval.workbench import create_workbench_app
from context_hub.delivery import external_delivery
from context_hub.store import HubStore
from contextlib import closing
p = Path(sys.argv[1]) / 'data'
with closing(HubStore(p, read_only=True)) as store:
    assert {r["kind"] for r in store.list_raw(agent=True)} >= {"feed_view", "feed_reaction"}
    with external_delivery():
        assert not store.list_raw(agent=True)
with TestClient(create_workbench_app(p)) as client:
    def get(path):
        res = client.get('/api/channels/browser/' + path)
        res.raise_for_status()
        return res.json()
    report = get('objects?limit=100')
    for post in report['items']:
        post['actions'] = [row['action'] for row in get('objects/' + post['id'])['history'] if row['action']]
    print(json.dumps(report))
""", str(root)], capture_output=True, text=True, timeout=30,
        env={**os.environ, "HOME": str(root), "CFFIXED_USER_HOME": str(root)})
    assert result.returncode == 0, result.stderr[-1000:]
    return json.loads(result.stdout)


def verify(dist, plans):
    targets, expected, active_pages = {}, [], set()
    with browser_run(dist, plans[0][1], False) as (root, page, _, _, _):
        for origin, _, fixture, plan in plans:
            # Page routes preempt the context route for the additional fixtures.
            # All other requests remain denied, except the isolated Hub.
            def serve(route, _request, html=fixture):
                if route.request.resource_type == "document":
                    route.fulfill(content_type="text/html; charset=utf-8", body=html)
                else:
                    route.abort()

            page.route(origin + "/**", serve)
            primary = plan["action"]
            cards = plan["cards"]
            for path, text, author in cards:
                targets[origin + path] = (text, author, primary)
            current = origin + plan["start"]
            active_pages.add(current)
            page.goto(current + "?source=PRIVATE")
            page.wait_for_timeout(1100)  # Measure a real dwell longer than the 750 ms exposure threshold.
            for index, undo in ((0, False), (1, False), (0, True)):
                for control, action in (("primary", primary), ("save", "save")):
                    page.locator(f'#card-{index} [data-action="{control}"]').click()
                    expected.append((origin + cards[index][0], ("un" if undo else "") + action))
                wait_for_events(root, page, lambda rows: sum(r["kind"] == "feed_reaction" for r in rows) >= len(expected))
            if plan.get("detail"):
                target = origin + cards[2][0]
                active_pages.add(target)
                page.goto(target + "?source=PRIVATE")
                page.wait_for_timeout(1000)
                page.locator('#card-2 [data-action="save"]').click()
                expected.append((target, "save"))
                wait_for_events(root, page, lambda rows: sum(r["kind"] == "feed_reaction" for r in rows) >= len(expected))
            # Same markup and genuine clicks on a blocked route must yield nothing.
            page.goto(origin + plan["blocked"])
            page.wait_for_timeout(1050)
            page.locator('#card-0 [data-action="primary"]').click()
            page.wait_for_timeout(950)
            page.goto("about:blank")
        want_views = len(targets) + sum(bool(plan.get("detail")) for *_, plan in plans)
        wait_for_events(root, page, lambda rows: sum(r["kind"] == "feed_view" for r in rows) >= want_views)
        rows = events(root)
        assert "PRIVATE" not in str(rows)
        assert all(e["privacy"]["tier"] == "shareable" and e["privacy"]["locked"]
                   and e["privacy"]["device_bound"] is True for e in rows)
        assert all(e["content"]["url"] in active_pages for e in rows)
        assert {e["kind"] for e in rows} <= {"feed_view", "feed_reaction", "reading_progress"}
        views = {r["provenance"]["source_id"]: r for r in rows if r["kind"] == "feed_view"}
        assert len(views) == want_views
        for view in views.values():
            ctx, content = view["context"], view["content"]
            text, author, _ = targets[ctx["item_url"]]
            assert content["text"] == text and content["author"] == author, content
            assert ctx["item_visible_ms"] >= 750
        actual = []
        for row in rows:
            if row["kind"] != "feed_reaction":
                continue
            ctx = row["context"]
            assert ctx["reaction_evidence"] == "ui_transition", ctx
            view = views[f"mv3:{ctx['visit_id']}#view-{ctx['view_seq']}"]["context"]
            assert all(ctx[k] == view[k] for k in ("item_ref", "item_url", "profile_ref", "page_ref"))
            actual.append((ctx["item_url"], ctx["reaction"]))
        assert actual == expected, actual
        result = workbench(root)
        q = result["quality"]
        assert q["linked_actions"] == q["eligible_actions"] == len(expected), q
        posts = {item["url"]: item for item in result["items"]}
        assert len(result["items"]) == len(posts) and set(posts) == set(targets)
        for url, item in posts.items():
            text, author, primary = targets[url]
            assert (item["text"], item["author"]) == (text, author)
            history = [a for address, a in reversed(expected) if address == url]
            assert item["actions"] == history
            for action, state in (("like", "liked"), ("upvote", "upvoted"), ("save", "saved")):
                latest = next((a for a in history if a in (action, "un" + action)), None)
                assert item["relationship"][state]["value"] is (None if latest is None else latest == action)
        print(json.dumps({"profiles": len(plans), "cards": len(posts), "views": len(views),
                          "actions": len(actual), "linked": q["linked_actions"], "blocked_pages": len(plans),
                          "origins": [urlsplit(origin).hostname for origin, *_ in plans]}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, default=Path("extensions/browser/dist"))
    parser.add_argument("--profiles", type=Path, nargs="+")
    args = parser.parse_args()
    profiles = args.profiles or [Path(p) for p in os.environ.get("RAW_MEMORY_FEED_PROFILES", "").split(os.pathsep) if p]
    verify(args.dist, cases(profiles))
