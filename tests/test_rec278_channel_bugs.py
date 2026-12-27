"""Regression tests for surgical channel & calendar bugfixes (REC-278, REC-271, REC-274, REC-277)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from context_eval.workbench import _render_workbench_html
from context_hub.models import now_ms
from context_hub.store import HubStore

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _find_jsdom_node_modules() -> Path:
    candidates = [_REPO_ROOT / "extensions" / "browser" / "node_modules"]
    try:
        common = subprocess.check_output(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=str(_REPO_ROOT),
            text=True,
        ).strip()
        if common:
            candidates.append(
                (_REPO_ROOT / common).resolve().parent / "extensions" / "browser" / "node_modules"
            )
    except Exception:
        pass
    for c in candidates:
        if (c / "jsdom").exists():
            return c
    raise RuntimeError(f"jsdom not found in {candidates}")


def _run_jsdom_script(tmp_path: Path, name: str, script: str) -> dict:
    node_bin = shutil.which("node")
    assert node_bin, "node is required for Workbench JSDOM tests"
    nm = _find_jsdom_node_modules()
    payload_path = tmp_path / f"{name}_payload.json"
    payload_path.write_text(
        json.dumps({"html": _render_workbench_html(modular=False)}),
        encoding="utf-8",
    )
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin:/opt/homebrew/bin", "NODE_PATH": str(nm)}
    proc = subprocess.run(
        [node_bin, "-e", script, str(payload_path)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert proc.returncode == 0, f"JSDOM script failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    return json.loads(lines[-1])


def test_calendar_names_do_not_pollute_global_projects_on_ingest_or_legacy_rows(tmp_path: Path) -> None:
    """REC-278: Calendar/list names like 'US Holidays' must never pollute Active Projects."""
    hub = HubStore(tmp_path / "hub")
    ts = now_ms()

    # 1. Nearby coding event on same device — calendar events must NOT inherit its project
    hub.ingest_event(
        {
            "source": "ai_chat",
            "kind": "turn",
            "t_start": ts,
            "actor": "owner",
            "device_id": "dev-cal-test",
            "project": "real-engineering-project",
            "content": {"title": "Coding session", "text": "Working on parser"},
            "provenance": {"connector": "test", "source_id": "chat-1"},
            "privacy": {"tier": "shareable"},
        }
    )

    # 2. Calendar event echoing calendar name in `project` (legacy plugin payload shape)
    ev_holiday = hub.ingest_event(
        {
            "source": "calendar.local",
            "kind": "calendar_event",
            "t_start": ts + 30_000,
            "t_end": ts + 86_430_000,
            "actor": "owner",
            "device_id": "dev-cal-test",
            "project": "US Holidays",
            "content": {"title": "Public Holiday", "text": "Public Holiday"},
            "context": {"calendar": "US Holidays", "all_day": True},
            "provenance": {"connector": "test-cal", "source_id": "cal:hol:1"},
            "privacy": {"tier": "local_only"},
        }
    )
    assert ev_holiday["event"].get("project") is None

    # 3. Reminder echoing list name in `project`
    ev_rem = hub.ingest_event(
        {
            "source": "calendar.local",
            "kind": "reminder",
            "t_start": ts + 60_000,
            "actor": "owner",
            "device_id": "dev-cal-test",
            "project": "Personal Errands",
            "content": {"title": "Buy milk", "text": "Buy milk"},
            "context": {"list": "Personal Errands", "has_due_date": False},
            "provenance": {"connector": "test-cal", "source_id": "rem:errand:1"},
            "privacy": {"tier": "local_only"},
        }
    )
    assert ev_rem["event"].get("project") is None

    # 4. Calendar event with genuinely distinct explicit project keeps it
    ev_explicit = hub.ingest_event(
        {
            "source": "calendar.local",
            "kind": "calendar_event",
            "t_start": ts + 90_000,
            "t_end": ts + 3_690_000,
            "actor": "owner",
            "device_id": "dev-cal-test",
            "project": "launch-roadmap",
            "content": {"title": "Launch review", "text": "Launch review"},
            "context": {"calendar": "Personal"},
            "provenance": {"connector": "test-cal", "source_id": "cal:launch:1"},
            "privacy": {"tier": "shareable"},
        }
    )
    assert ev_explicit["event"].get("project") == "launch-roadmap"

    # 5. Simulate legacy pre-fix SQLite row + episode where project='us-holidays' was already persisted
    with hub._tx(True) as conn:
        conn.execute(
            "UPDATE raw_events SET project = 'us-holidays' WHERE id = ?",
            (ev_holiday["event"]["id"],),
        )
        conn.execute(
            "INSERT OR IGNORE INTO event_anchors(event_id, anchor) VALUES (?, ?)",
            (ev_holiday["event"]["id"], "project:us-holidays"),
        )
        if ev_holiday.get("episode_id"):
            conn.execute(
                "UPDATE episodes SET project = 'us-holidays' WHERE id = ?",
                (ev_holiday["episode_id"],),
            )

    # 6. Mixed polluted + legitimate calendar.local rows under the same project name ("launch-roadmap"):
    # polluted row has a far-future timestamp that must NOT leak into last_activity_ms.
    future_ts = ts + 30 * 86_400_000
    ev_polluted_same = hub.ingest_event(
        {
            "source": "calendar.local",
            "kind": "calendar_event",
            "t_start": future_ts,
            "t_end": future_ts + 3_600_000,
            "actor": "owner",
            "device_id": "dev-cal-test",
            "content": {"title": "Subscribed feed event", "text": "Subscribed feed event"},
            "context": {"calendar": "Launch Roadmap"},
            "provenance": {"connector": "test-cal", "source_id": "cal:polluted-same:1"},
            "privacy": {"tier": "shareable"},
        }
    )
    with hub._tx(True) as conn:
        conn.execute(
            "UPDATE raw_events SET project = 'launch-roadmap' WHERE id = ?",
            (ev_polluted_same["event"]["id"],),
        )

    projs_all = {p["project"]: p for p in hub.list_projects(agent=False)}
    assert "us-holidays" not in projs_all
    assert "personal-errands" not in projs_all
    assert "real-engineering-project" in projs_all
    assert "launch-roadmap" in projs_all
    assert projs_all["launch-roadmap"]["event_count"] == 1
    assert projs_all["launch-roadmap"]["last_activity_ms"] == ts + 90_000

    projs_agent = {p["project"] for p in hub.list_projects(agent=True)}
    assert "us-holidays" not in projs_agent
    assert "launch-roadmap" in projs_agent

    # 7. reconcile_projects() permanently heals legacy polluted calendar rows & episodes
    hub.reconcile_projects()
    with hub._tx(False) as conn:
        raw_proj = conn.execute(
            "SELECT project FROM raw_events WHERE id = ?", (ev_holiday["event"]["id"],)
        ).fetchone()[0]
        assert raw_proj is None
        bad_anchor = conn.execute(
            "SELECT 1 FROM event_anchors WHERE event_id = ? AND anchor = 'project:us-holidays'",
            (ev_holiday["event"]["id"],),
        ).fetchone()
        assert bad_anchor is None
        if ev_holiday.get("episode_id"):
            ep_proj = conn.execute(
                "SELECT project FROM episodes WHERE id = ?", (ev_holiday["episode_id"],)
            ).fetchone()[0]
            assert ep_proj is None
        mixed_proj = conn.execute(
            "SELECT project FROM raw_events WHERE id = ?", (ev_polluted_same["event"]["id"],)
        ).fetchone()[0]
        assert mixed_proj is None


def test_native_calendar_sensor_swift_fixes() -> None:
    """REC-278: NativeCalendarSensor stops writing calendar/list to project, refreshes store, filters subscriptions."""
    cal_src = (
        _REPO_ROOT / "native/RawMemoryApp/Sources/RawMemoryApp/NativeCalendarSensor.swift"
    ).read_text(encoding="utf-8")
    state_src = (_REPO_ROOT / "native/RawMemoryApp/Sources/RawMemoryApp/AppState.swift").read_text(
        encoding="utf-8"
    )
    web_src = (
        _REPO_ROOT / "native/RawMemoryApp/Sources/RawMemoryApp/WorkbenchWebView.swift"
    ).read_text(encoding="utf-8")

    assert '"project": calName' not in cal_src
    assert '"project": listName' not in cal_src
    assert "store.refreshSourcesIfNecessary()" in cal_src
    assert "store.reset()" in cal_src
    assert "includeSubscriptions: Bool = false" in cal_src
    assert "$0.type != .subscription" in cal_src
    assert "calendarsScanned" in cal_src
    assert "reminderListsScanned" in cal_src
    assert "skippedSubscriptionCalendars" in cal_src
    assert "private let localDateFormatter" not in cal_src
    assert "private let isoFormatter" not in cal_src
    assert "includeSubscriptions" in state_src
    assert "activeCalendarSyncTask" in state_src
    assert 'body["includeSubscriptions"]' in web_src


def test_window_focus_rows_preserve_legacy_restrictions(tmp_path: Path) -> None:
    script = r"""
const { JSDOM } = require('jsdom');
const { html } = JSON.parse(require('fs').readFileSync(process.argv[1], 'utf8'));
const dom = new JSDOM(html, {
  url: 'http://127.0.0.1:8765/#channels/window',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(w) {
    w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    w.fetch = () => new Promise(() => {});
  },
});
const w = dom.window;
const state = w.eval('STATE');
const host = w.document.createElement('section');
const render = items => {
  state.rawStreamSource = 'window';
  state.rawStreamData = { items, total: items.length };
  host.innerHTML = w.renderRawStreamPluginWorkspace({ source: 'window', counts: { total: items.length } });
};
render([]);
const empty = Boolean(host.querySelector('.window-stream .empty'));
const row = { source: 'window', app_name: 'Editor', t_start: 1800000000000, dwell_ms: 12000 };
render([
  { ...row, id: 'current', privacy_tier: 'shareable', context: { window_title: 'Draft <em>1</em>' } },
  { ...row, id: 'legacy', privacy_tier: 'local_only', context: {} },
]);
const legacy = host.querySelector('.window-stream .feed-row[data-event-id="legacy"]');
console.log(JSON.stringify({
  empty,
  title: host.querySelector('.feed-row[data-event-id="current"] .feed-sub-clip').textContent,
  promotable: Array.from(host.querySelectorAll('[data-ch-action="promote-raw"]'), el => el.dataset.eventId),
  restricted: legacy.querySelector('.ch-legacy-label').textContent,
  retractable: Boolean(legacy.querySelector('[data-ch-action="delete-raw"]')),
}));
w.close();
"""
    assert _run_jsdom_script(tmp_path, "window_focus", script) == {
        "empty": True,
        "title": "Draft <em>1</em>",
        "promotable": ["current"],
        "restricted": "旧版受限记录",
        "retractable": True,
    }


def test_channel_ui_bugs_calendar_allday_permission_banner_and_title_sanitization(
    tmp_path: Path,
) -> None:
    """JSDOM verification for REC-278 (all-day + permission banner), REC-271 (\\n), REC-274 (↩), REC-277 (prefix + CSS)."""
    css_src = (
        _REPO_ROOT / "packages/eval/src/context_eval/workbench_assets/workbench.css"
    ).read_text(encoding="utf-8")
    assert "flex: 0 0 auto; overflow: visible;" in css_src
    assert "flex: 1 1 auto; min-height: 0; overflow-y: auto;" in css_src
    assert ".raw-detail-title" in css_src
    assert ".cal-perm-banner" in css_src

    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#channels/calendar.local',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.matchMedia = () => ({ matches: false, addEventListener: () => {}, removeEventListener: () => {} });
    win.fetch = () => Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({ ok: true, items: [], channels: [] }),
    });
    win.webkit = {
      messageHandlers: {
        nativeAction: { postMessage: () => {} },
      },
    };
  },
});

const w = dom.window;
const STATE = w.eval('STATE');
const tMidStart = new Date(2026, 11, 15, 0, 0, 0, 0).getTime();
const tMidEnd = new Date(2026, 11, 16, 0, 0, 0, 0).getTime();
const t2359End = new Date(2026, 11, 15, 23, 59, 0, 0).getTime();
const tMeetStart = new Date(2026, 11, 15, 9, 30, 0, 0).getTime();
const tMeetEnd = new Date(2026, 11, 15, 10, 30, 0, 0).getTime();
const tMidnightMeetEnd = new Date(2026, 11, 15, 1, 0, 0, 0).getTime();
// Simulate a 23-hour DST spring-forward day (00:00 -> 23:59 spans 22h 59m)
const origFmtClockOnly = w.fmtClockOnly;
w.fmtClockOnly = (ms) => {
  if (ms === 1000) return '00:00';
  if (ms === 1000 + (22 * 60 + 59) * 60 * 1000) return '23:59';
  return origFmtClockOnly(ms);
};
const dstSpringAllDay = w._isAllDayCalendarEvent({
  kind: 'calendar_event',
  t_start: 1000,
  t_end: 1000 + (22 * 60 + 59) * 60 * 1000,
  context: {},
});
w.fmtClockOnly = origFmtClockOnly;

// 1. All-day detection checks
const allDayChecks = {
  explicitFlag: w._isAllDayCalendarEvent({ kind: 'calendar_event', t_start: tMeetStart, t_end: tMeetEnd, context: { all_day: true } }),
  midnight24h: w._isAllDayCalendarEvent({ kind: 'calendar_event', t_start: tMidStart, t_end: tMidEnd, context: {} }),
  midnightSameInstant: w._isAllDayCalendarEvent({ kind: 'calendar_event', t_start: tMidStart, t_end: tMidStart, context: {} }),
  midnightTo2359: w._isAllDayCalendarEvent({ kind: 'calendar_event', t_start: tMidStart, t_end: t2359End, context: {} }),
  regularMeeting: w._isAllDayCalendarEvent({ kind: 'calendar_event', t_start: tMeetStart, t_end: tMeetEnd, context: {} }),
  midnightOneHourMeeting: w._isAllDayCalendarEvent({ kind: 'calendar_event', t_start: tMidStart, t_end: tMidnightMeetEnd, context: {} }),
  reminderNeverAllDay: w._isAllDayCalendarEvent({ kind: 'reminder', t_start: tMidStart, t_end: tMidEnd, context: { all_day: true } }),
};

// 2. Calendar view with existing 4 holiday rows + calOk=false MUST still show permission banner & "全天"
STATE.nativeStatus = { ok: true, permissions: { calendar: false, reminders: false, calendarState: 'not_determined' } };
STATE.rawStreamSource = 'calendar.local';
STATE.rawStreamData = {
  total: 4,
  shareable: 0,
  local_only: 4,
  by_kind: { calendar_event: 4 },
  by_sub: { 'US Holidays': 4 },
  items: [
    { id: 'c1', kind: 'calendar_event', title: 'Sample Holiday', t_start: tMidStart, t_end: tMidEnd, privacy_tier: 'local_only', context: { calendar: 'US Holidays' }, body_text: 'Sample Holiday' },
    { id: 'c2', kind: 'calendar_event', title: 'End Of Day Holiday', t_start: tMidStart, t_end: t2359End, privacy_tier: 'local_only', context: { calendar: 'US Holidays' }, body_text: 'End Of Day Holiday' },
    { id: 'c3', kind: 'calendar_event', title: 'Design Sync', t_start: tMeetStart, t_end: tMeetEnd, privacy_tier: 'shareable', context: { calendar: 'Personal' }, body_text: 'Design Sync' },
  ],
};
const calHtml = w.renderCalendarWorkspace({ source: 'calendar.local', plugin_id: 'cal-local', name: '日历', is_plugin: true, counts: { total: 4 } });
const calWrap = w.document.createElement('div');
calWrap.innerHTML = calHtml;
const calBanner = calWrap.querySelector('.cal-perm-banner');
const calTimes = Array.from(calWrap.querySelectorAll('.feed-time')).map(n => n.textContent.trim());

// 2b. Onboarding (total=0) MUST render .cal-sync-receipt after a 0-event native sync & handle write_only chip
STATE.nativeStatus = { ok: true, permissions: { calendar: false, reminders: false, calendarState: 'write_only' } };
STATE.lastCalendarSyncResult = { ok: true, syncedAtMs: tMeetStart, note: '系统日历同步完成（已扫描 2 个个人日历）' };
STATE.rawStreamData = { total: 0, shareable: 0, local_only: 0, by_kind: {}, by_sub: {}, items: [] };
const onboardHtml = w.renderCalendarWorkspace({ source: 'calendar.local', plugin_id: 'cal-local', name: '日历', is_plugin: true, counts: { total: 0 } });
STATE.lastCalendarSyncResult = null;

// 3. Title sanitization: literal \n in IM, ↩ in clipboard, [语音 MM-DD HH:mm] in voice
const cleanLiteralEsc = w._cleanInlineDisplayText('Team Alpha\\nRoom B\nNotes\tHere');
const cleanReturnGlyph = w._cleanInlineDisplayText('Line one ↩ Line two ↩ Line three');
const cleanVoicePrefix = w._cleanVoiceDisplayTitle('[语音 12-15 09:30] 讨论下周路线图');

// Verify IM mid-list cleans literal \n AND search matches the cleaned title
STATE.sessionQuery = 'project room subteam';
const imMidHtml = w.buildConnectorMidListHtml({
  chat_allowlist: { allow_sessions: [], project_map: {} },
  im_sessions: [
    { source: 'chat.sample', session_id: 's1', session_name: 'Project Room\\nSubteam', message_count: 5, privacy_tier: 'local_only', is_group: true },
  ],
}, 'chat.sample');
STATE.sessionQuery = '';

// Verify raw-stream voice workspace renders stripped voice title + compact head classes
STATE.rawStreamSource = 'voice';
STATE.rawStreamSelectedId = 'v1';
STATE.rawStreamData = {
  total: 1,
  shareable: 1,
  local_only: 0,
  by_kind: { voice_transcript: 1 },
  by_sub: { local_asr: 1, apple_speech: 0 },
  stats: { total_duration_seconds: 60, verified_count: 0, asr_count: 1 },
  items: [
    { id: 'v1', source: 'voice', kind: 'voice_transcript', title: '[语音 12-15 09:30] 讨论下周路线图', body_text: '讨论下周路线图', t_start: tMeetStart, privacy_tier: 'shareable', duration_seconds: 60, asr_engine: 'local_asr', context: {} },
  ],
};
const voiceHtml = w.renderRawStreamPluginWorkspace({ source: 'voice', name: '语音记录', is_plugin: false, counts: { total: 1 } });

console.log(JSON.stringify({
  allDayChecks,
  dstSpringAllDay,
  hasCalPermBanner: Boolean(calBanner),
  hasCalPermBtn: Boolean(calWrap.querySelector('[data-ch-action="open-native-settings"][data-pane="calendars"]')),
  hasRemPermBtn: Boolean(calWrap.querySelector('[data-ch-action="open-native-settings"][data-pane="reminders"]')),
  calHeaderAmber: calHtml.includes('日历权限待开启'),
  onboardHasSyncReceipt: onboardHtml.includes('cal-sync-receipt') && onboardHtml.includes('已扫描 2 个个人日历'),
  onboardHasWriteOnly: onboardHtml.includes('日历权限：需完全访问'),
  calTimes,
  cleanLiteralEsc,
  cleanReturnGlyph,
  cleanVoicePrefix,
  imHasNoLiteralBackslashN: !imMidHtml.includes('\\n') && imMidHtml.includes('Project Room Subteam'),
  voiceHasCleanTitle: voiceHtml.includes('讨论下周路线图') && !voiceHtml.includes('[语音 12-15 09:30]'),
  voiceHasDetailClamp: voiceHtml.includes('raw-detail-title'),
  voiceHasCompactMeta: voiceHtml.includes('mid-head-meta'),
}));
"""
    res = _run_jsdom_script(tmp_path, "rec278_channel_bugs", script)
    assert res["allDayChecks"] == {
        "explicitFlag": True,
        "midnight24h": True,
        "midnightSameInstant": True,
        "midnightTo2359": True,
        "regularMeeting": False,
        "midnightOneHourMeeting": False,
        "reminderNeverAllDay": False,
    }
    assert res["dstSpringAllDay"] is True
    assert res["hasCalPermBanner"] is True
    assert res["hasCalPermBtn"] is True
    assert res["hasRemPermBtn"] is True
    assert res["calHeaderAmber"] is True
    assert res["onboardHasSyncReceipt"] is True
    assert res["onboardHasWriteOnly"] is True
    assert res["calTimes"] == ["全天", "全天", "09:30–10:30"]
    assert res["cleanLiteralEsc"] == "Team Alpha Room B Notes Here"
    assert res["cleanReturnGlyph"] == "Line one Line two Line three"
    assert res["cleanVoicePrefix"] == "讨论下周路线图"
    assert res["imHasNoLiteralBackslashN"] is True
    assert res["voiceHasCleanTitle"] is True
    assert res["voiceHasDetailClamp"] is True
    assert res["voiceHasCompactMeta"] is True


def test_channel_refresh_preserves_receipts_and_exposes_retry(tmp_path: Path) -> None:
    script = r"""
const {JSDOM} = require("jsdom");
const payload = JSON.parse(require("node:fs").readFileSync(process.argv[1], "utf8"));
const dom = new JSDOM(payload.html, {
  url:"http://127.0.0.1:8765/#channels/ai_chat", runScripts:"dangerously",
  beforeParse(w) {
    w.matchMedia = () => ({matches:false, addEventListener(){}, removeEventListener(){}});
    w.fetch = async () => ({ok:true, json:async()=>({channels:[],items:[]})});
  }
});
const w = dom.window, state = w.eval("STATE"), result = {};
(async () => {
  await new Promise(resolve=>setTimeout(resolve,30));
  const calendar = {source:"calendar.local",name:"Calendar",counts:{total:0}};
  Object.assign(state,{rawStreamSource:calendar.source,rawStreamData:{total:0,items:[]},
    rawStreamError:"offline",showChatConfig:false});
  result.calendarError = w.renderCalendarWorkspace(calendar).includes("data-raw-stream-error");
  w.hasNativeActionBridge = ()=>true;
  w.syncCalendarViaNativeEventKit = async()=>({ok:false,note:"denied"});
  result.native = await w._warehouseSyncOne(calendar);
  w.syncCalendarViaNativeEventKit = async()=>({ok:false,status:"primer_opened"});
  result.primer = await w._warehouseSyncOne(calendar);
  const ai = {source:"ai_chat",name:"AI",collector_name:"ai_chat"};
  const channels = {channels:[ai]};
  Object.assign(state,{channels,tab:"channels",selectedChannel:"ai_chat",showChatConfig:true});
  const turns = [{role:"user",text:"sample"}], sessions = [{session_id:"fixture",title:"sample"}];
  const report = {status:"degraded",has_gaps:true,gaps:{tool:{pending_bodies:2}}};
  const messages = [];
  w.showToast = text=>messages.push(text);
  w.fetch = async path=>({ok:true,json:async()=>path.endsWith("/sync") ? {report}
    : path.endsWith("/status") ? channels : path.includes("/sessions?") ? {sessions} : {turns}});
  await w.triggerFirstPartyChannelSync("ai_chat","ai_chat");
  result.gaps = w.renderAIChatWorkspace(ai).includes("消息正文尚未写入");
  w.fetch = async()=>({ok:false,status:500,json:async()=>({detail:"failure"})});
  await w.loadChannels();
  result.keptStatus = state.channels === channels;
  state.showChatConfig = false;
  await w.loadAIChatSessions(80);
  result.keptList = state.aiSessionsData?.sessions === sessions;
  result.retryList = w.renderAIChatWorkspace(ai).includes('data-ch-action="ai-list-page" data-offset="80"');
  w.fetch = async path=>({ok:true,json:async()=>path.includes("/sessions?") ? {sessions} : {turns}});
  await w.loadAIChatSessions(80);
  w.fetch = async()=>{throw Error("offline")};
  await w.openAIChatSession("fixture", false, "", 160);
  result.keptTurns = state.aiSessionTurns === turns;
  result.retryTurns = w.renderAIChatWorkspace(ai).includes('data-ch-action="ai-turn-page" data-offset="160"');
  w.fetch = async()=>({ok:true,json:async()=>({turns})});
  await w.openAIChatSession("fixture", false, "", 160);
  result.recovered = !w.renderAIChatWorkspace(ai).includes('role="alert"');
})().catch(e=>result.error=String(e)).finally(()=>{console.log(JSON.stringify(result));w.close()});
"""
    result = _run_jsdom_script(tmp_path, "channel_refresh", script)
    assert result["calendarError"], result
    assert result["native"] == {"ok": False, "detail": "denied"}
    assert result["primer"]["ok"] is False
    assert result["gaps"]
    assert result["keptStatus"] and result["keptList"] and result["retryList"]
    assert result["keptTurns"] and result["retryTurns"] and result["recovered"]
