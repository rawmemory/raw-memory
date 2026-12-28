"""Exercise desktop and narrow Workbench routes with synthetic, offline HTTP fixtures.

Run with Playwright and Chromium installed. Pass --browser to use an existing
local Chrome. The smoke test never starts a daemon or opens a user profile.
"""

import argparse
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

from context_eval.workbench import _render_workbench_html


def check(wb, html, width, output):
    p = wb.new_page(viewport={"width": width, "height": 825}, service_workers="block")
    errors = []
    posts = []
    state = dict(time="20:30", rev=1, stage=1)
    p.on("pageerror", lambda e: errors.append(str(e)))

    profile_requests = []

    def intercept(r):
        u = r.request.url.split("?")[0]
        method = r.request.method
        if r.request.resource_type == "document":
            return r.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)
        if method == "POST":
            posts.append(u.split("8765")[-1])
        d = {}
        if u.endswith("/api/v1/dream/config"):
            if method == "POST":
                v = r.request.post_data_json
                assert v["schedule_action"] == "reschedule"
                state["time"] = f"{v['schedule_hour']:02d}:{v['schedule_minute']:02d}"
                state["rev"] += 1
            h, m = map(int, state["time"].split(":"))
            d = dict(
                config=dict(
                    enabled=True,
                    runner_mode="auto",
                    auto_triage_noise=True,
                    schedule_hour=h,
                    schedule_minute=m,
                ),
                scheduler=dict(
                    app_schedule="configured",
                    schedule_label=state["time"],
                    enabled=True,
                    schedule_revision=str(state["rev"]).zfill(64),
                ),
                runners=dict(
                    active_runner="codex",
                    recommended_runner="codex",
                    has_automated_runner=True,
                    runners=[],
                ),
            )
        if u.endswith("/api/v1/dream/lifecycle"):
            d = dict(
                storage="markdown",
                counts={},
                expiring_soon=[],
                expired_recent=[],
                conflict_candidates=[],
            )
        if u.endswith("/api/todos/brief/read"):
            assert r.request.post_data_json["id"] == "article2"
            assert r.request.post_data_json["stamp"] == "c" * 64
            d = {"text": "阅读原文已重新核对", "source": "browser"}
        if u.endswith("/api/todos"):
            d = dict(items=[], processed=1, as_of_ms=1)
        if u.endswith("/api/todos/brief"):
            assert r.request.headers.get("x-raw-memory-workbench") == "todos"
            if state["stage"] == 3:
                return r.fulfill(status=503, json={})
            now = int(time.time() * 1000)
            d = dict(
                items=[dict(id="meeting", stamp="a" * 64, type="meeting",
                            at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time()+3600)),
                            title="评审会改到一小时后")],
                browser_context=[
                    dict(title="试用体验分析", evidence_id="article", stamp="b" * 64,
                         last_seen_ms=now, visit_count=1),
                    dict(title="昨天的阅读笔记", evidence_id="article2", stamp="c" * 64,
                         last_seen_ms=now - 86400000, visit_count=2),
                ] if state["stage"] == 1 else [],
            )
        if u.endswith("/api/todos/day"):
            assert r.request.headers.get("x-raw-memory-workbench") == "todos"
            base = dict(owner="self", evidence_count=1, version=1, last_ms=1)
            d = dict(
                as_of_ms=int(time.time() * 1000),
                items=[
                    dict(**base, id="work", title="核对安装流程",
                         status="self" if state["stage"] == 1 else "done"),
                    dict(**base, id="unconfirmed", title="尚无依据", status="verify"),
                    dict(**base, id="next", title="发出试用邀请", status="self"),
                ],
            )
        if u.endswith("/api/v1/today/pulse"):
            d = dict(
                recall={},
                rhythm={"days": []},
                echoes=[],
                recent_memories=[
                    dict(
                        id="sample-" + str(i),
                        title=title,
                        body=body,
                        updated_at=int(time.time() * 1000) - i * 60000,
                        kind="fact",
                        primary_source="calendar.local",
                    )
                    for i, (title, body) in enumerate(
                        [
                            (
                                "下一场评审会改到 15:30",
                                "评审会在三楼会议室举行，带上这周的试用反馈。",
                            ),
                            ("明天的项目例会取消", "进度改为在团队文档里更新。"),
                            ("周三核对安装流程", "先走一遍新机安装，再确认旧版本升级。"),
                            ("周五回访试用用户", "重点了解第一次使用时遇到的问题。"),
                        ]
                    )
                ],
            )
        if u.endswith("/api/v1/dream/runs"):
            d = {"runs": []}
        if u.endswith("/api/channels/status"):
            d = {"channels": [], "im_sessions": [], "doctors": {}}
        if u.endswith("/api/plugins"):
            d = {"plugins": []}
        if u.endswith("/api/v1/feed/memory-diffs"):
            d = {"batches": [], "acknowledged_ids": []}
        if u.endswith("/api/timeline/memory"):
            d = {"items": [], "recent_memories": []}
        if u.endswith("/api/memory/atlas"):
            d = dict(
                memories=[],
                decisions=[],
                summary={"active_memories": 0},
                user_profile={},
                project_profiles={
                    "alpha-core": {"summary": "示例研发项目"},
                    "beta-docs": {"summary": "示例文档项目"},
                },
            )
        if u.endswith("/api/memory/project-profiles"):
            profile_requests.append(r)
            return
        if u.endswith("/api/v2/md-memory/index"):
            d = {"enabled": False}
        if u.endswith("/api/v1/onboarding/state"):
            d = {"completed": True, "dismissed": False, "should_auto_show": False}
        if u.endswith("/api/channels/warehouse-summary"):
            d = {"sources": [], "channels": []}
        if u.endswith("/api/v1/connect/overview") or u.endswith("/api/agents/status"):
            a = dict(
                connected_count=1,
                installed_count=2,
                clients=[
                    dict(
                        id="codex",
                        name="Codex",
                        connected=True,
                        installed=True,
                        default_channel_mode="lite",
                        needs_upgrade=False,
                        restart_hint="新开 Codex 会话即可生效",
                    ),
                    dict(
                        id="assistant", name="示例助手", detected=True, default_channel_mode="cli"
                    ),
                ],
            )
            d = {"local": a} if "overview" in u else a
        if u.endswith("/api/todos/sources/alerts"):
            d = dict(blocked=3, review=0, setup=0, paused=False, as_of_ms=int(time.time() * 1000))
        if u.endswith("/api/todos/sources/health"):
            now = int(time.time() * 1000)
            d = dict(
                as_of_ms=now,
                writes_48h=14,
                older_than_30d=0,
                future=0,
                capture_windows={"ai_chat": 30},
                channels=[
                    dict(
                        source=z,
                        kind=k,
                        days=[i % 6 for i in range(30)],
                        count_48h=7,
                        count_7d=24,
                        count_30d=75,
                        status="observed",
                        last_event_ms=now - 500000,
                        last_write_ms=now - 400000,
                    )
                    for z, k in [("browser", "page_visit"), ("window", "window_focus")]
                ],
            )
        return r.fulfill(json=d)

    p.route("**/*", intercept)
    p.context.set_offline(True)
    p.add_init_script("localStorage.setItem('rawmemory_quickstart_dismissed_v1','1')")
    p.set_default_timeout(8000)
    p.goto("http://127.0.0.1:8765/#today")

    def grab(key):
        p.wait_for_function(
            "document.getAnimations().every(a=>a.effect.getTiming().iterations===Infinity || a.playState!=='running')"
        )
        assert p.evaluate("document.documentElement.scrollWidth<=innerWidth"), (key, width)
        if output:
            p.screenshot(path=output / f"{key}{width}.png", animations="disabled")
        print(key, width, p.url, flush=True)

    def tab(name):
        p.locator('.sb-primary [data-tab="' + name + '"]').click()

    p.wait_for_function("document.querySelector('.hb-sched-pill')?.textContent.includes('20:30')")
    day = p.locator("#hb-day-plan")
    day.get_by_text("昨天的阅读笔记").wait_for()
    assert "核对安装流程" in day.inner_text() and "尚无依据" not in day.inner_text()
    assert not p.locator("#tab-today .hb-fcard").count()
    grab("today")
    day.get_by_text("昨天的阅读笔记").click()
    p.get_by_text("阅读原文已重新核对").wait_for()
    assert posts == ["/api/todos/brief/read"], posts
    posts.clear()
    p.keyboard.press("Escape")
    tab("today")
    day.get_by_text("核对安装流程").wait_for()
    state["stage"] = 2
    day.get_by_text("刷新", exact=True).click()
    day.get_by_text("核对安装流程").wait_for(state="detached")
    assert "发出试用邀请" in day.inner_text() and "昨天的阅读笔记" not in day.inner_text()
    state["stage"] = 3
    day.get_by_text("刷新", exact=True).click()
    day.get_by_text("暂时无法读取日程", exact=False).wait_for()
    assert "发出试用邀请" in day.inner_text() and "评审会改到" not in day.inner_text()
    state["stage"] = 1
    p.locator(".hb-sched-pill").click()
    grab("organize")
    p.locator("#dc_time").select_option("21:30")
    p.locator('[data-dc-action="save-settings"]').click()
    p.wait_for_function("document.querySelector('.hb-sched-pill')?.textContent.includes('21:30')")
    p.locator("#dream-back").click()
    day.get_by_text("评审会改到一小时后").wait_for()
    assert p.url.endswith("#today")
    p.locator('[data-sb-action="open-settings"]:visible').first.click()
    p.locator('[data-settings-action="open-organize"]').click()
    p.locator("#dream-back").click()
    assert p.locator('[data-settings-action="open-feedback"]').is_visible()
    p.keyboard.press("Escape")
    tab("agents")
    p.locator(".ag-scope-explainer").wait_for(state="visible")
    grab("agents")
    p.locator('[data-ag-action="more-local"]').click()
    p.locator('#agLocalActions [data-chub-tab="portable"]').click()
    grab("brief")
    p.locator('#tab-agents [data-chub-tab="local"]').click()
    for sub in ["remote", "skills", "local"]:
        p.locator('#tab-agents [role=tab][data-chub-tab="' + sub + '"]').click()
        assert (
            p.locator('#tab-agents [role=tab][data-chub-tab="' + sub + '"]').get_attribute(
                "aria-selected"
            )
            == "true"
        )
    # Either detail can interrupt the other. Back must pop just one level
    # without dropping the unsaved time or sending another settings write.
    def edit_settings():
        p.locator('[data-sb-action="open-settings"]:visible').first.click()
        p.locator('[data-settings-action="open-organize"]').click()
        assert p.inner_text("#dream-back") == "返回设置"

    edit_settings()
    p.locator("#dc_time").select_option("22:30")
    p.locator("#captureAlert").click()
    p.locator(".ch-stats").wait_for()
    p.locator("[data-ch=close]").click()
    assert p.inner_text("#dream-back") == "返回设置"
    assert p.locator("#dc_time").input_value() == "22:30"
    p.locator("#dream-back").click()
    assert p.locator('[data-settings-action="open-organize"]').is_visible()
    p.keyboard.press("Escape")
    assert p.url.endswith("#agents")
    p.locator("#captureAlert").click()
    p.locator(".ch-stats").wait_for()
    edit_settings()
    p.locator("#dream-back").click()
    p.keyboard.press("Escape")
    assert p.url.endswith("#capture-health")
    p.locator("[data-ch=close]").click()
    assert p.url.endswith("#agents")
    assert [path for path in posts if path != "/api/diagnostics/client-error"] == ["/api/v1/dream/config"], posts
    tab("memory")
    p.locator("#projectSel").wait_for(state="visible")
    p.locator("#projectSel").select_option("alpha-core")
    p.wait_for_function(
        "document.querySelector('.sb-primary [data-tab=memory]')?.textContent.includes('alpha-core')"
    )
    assert p.locator("#projectSel").input_value() == "alpha-core"
    grab("projects")
    p.locator('[data-ma-action="memory-review"]').click()
    p.locator("#hb-feed-host").get_by_text("下一场评审会改到 15:30").first.wait_for()
    assert p.url.endswith("#memory-review")
    p.locator('#tab-memory-review [data-home-action="open-all-memories"]').first.click()
    p.locator("#tab-memory").wait_for(state="visible")
    p.locator("#projectSel").select_option("")
    p.wait_for_function(
        "!document.querySelector('.sb-primary [data-tab=memory]')?.textContent.includes('alpha-core')"
    )
    with p.expect_request("**/api/memory/project-profiles*"):
        p.locator('[data-ma-action="project-profiles"]').click()
    assert p.url.endswith("#profiles")
    page = p.locator("#tab-profiles")
    page.get_by_role("status").wait_for()
    assert len(profile_requests) == 1
    assert [path for path in posts if path != "/api/diagnostics/client-error"] == ["/api/v1/dream/config"], posts
    profile_requests.pop().fulfill(status=503, json={})
    page.get_by_role("alert").wait_for()
    assert "暂无项目档案" not in page.inner_text()
    with p.expect_request("**/api/memory/project-profiles*"):
        page.locator("[data-prof-action=retry]").click()
    profile_requests.pop().fulfill(json={"project_profiles": []})
    page.get_by_text("暂无项目档案").wait_for()
    grab("profiles")
    page.locator("[data-prof-action=back]").click()
    assert p.url.endswith("#memory")
    tab("warehouse")
    p.locator('[data-wh-action="capture-health"]').click()
    p.locator(".ch-stats").wait_for(state="visible")
    assert p.url.endswith("#capture-health") and p.locator("dialog.ch-health").count() == 0
    grab("health")
    p.locator("[data-ch=close]").click()
    assert p.url.endswith("#warehouse")
    p.locator('[data-wh-action="capture-health"]').click()
    p.reload()
    p.locator(".ch-stats").wait_for(state="visible")
    p.locator("[data-ch=close]").click()
    assert p.url.endswith("#warehouse")
    print("posts", posts, "errors", errors, flush=True)
    assert not errors, errors
    # The simulated 503 may emit a local error diagnostic. Never allow a second business write.
    assert [path for path in posts if path != "/api/diagnostics/client-error"] == ["/api/v1/dream/config"], posts
    assert posts.count("/api/diagnostics/client-error") <= 2, posts
    p.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", type=Path)
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(exist_ok=True, parents=True)
    html = _render_workbench_html()
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            executable_path=args.browser, headless=True, args=["--disable-background-networking"]
        )
        try:
            for width in (1280, 390):
                check(browser, html, width, args.screenshots)
        finally:
            browser.close()


if __name__ == "__main__":
    main()
