"""Exercise the owner-only object view through the actual Workbench event handlers."""

import subprocess
from pathlib import Path

from context_eval.workbench import _render_workbench_html


def test_browser_objects_lazy_queries_state_history_paging_and_withdrawal():
    script = r'''
    const { JSDOM } = require('jsdom');
    const assert = require('node:assert/strict');
    const html = require('fs').readFileSync(0, 'utf8');
    const jobs = [];
    const dom = new JSDOM(html, {
      url: 'http://127.0.0.1:8765/#channels/browser', runScripts: 'dangerously', pretendToBeVisual: true,
      beforeParse(w) {
        w.fetch = (path, options) => new Promise(resolve => jobs.push({
          url: new URL(path, w.location.href), signal: options?.signal,
          respond: (data) => resolve({ok: Boolean(data), json: async () => data}),
        }));
        w.matchMedia = () => ({matches: false, addEventListener() {}});
      }
    });
    const w = dom.window;
    const host = w.document.querySelector('#tab-channels');
    const get = sel => host.querySelector(sel);
    const click = name => get('[data-ch-action="browser-' + name + '"]').click();
    const select = (name,value) => {
      const node = get('select[name="' + name + '"]');
      node.value = value;
      node.dispatchEvent(new w.Event('change', {bubbles: true}));
    };
    const find = () => jobs.filter(job => job.url.pathname.startsWith('/api/channels/browser/objects'));
    const last = () => find().at(-1);
    const turn = () => new Promise(resolve => setImmediate(resolve));
    const at = 1800000000000;
    const record = {
      id:'first', type:'post', title:'River paths', domain:'sample.example', url:'javascript:alert(1)',
      author:'<svg onload=alert(1)>', text:'<img src=x onerror=alert(1)>', browser:'unknown',
      first_seen_ms:at-2000, last_seen_ms:at, history_count:5, attention:{visible_ms:1250,views:2,visits:1},
      relationship:{liked:{value:false, observed_at_ms:at}, saved:{value:true, observed_at_ms:at}},
      last_action:{action:'unlike',evidence:'ui_transition'}
    };
    const next = {
      ...record, id:'second', title:'Different card', type:'comment',
      relationship:{liked:{value:null,observed_at_ms:at}},
      last_action:{action:'like', evidence:'unconfirmed'}
    };
    const list = {items:[record,next],next_cursor:'?page=two&opaque',content_is_untrusted_data:true};
    const detail = {item:record,history:[
      {kind:'object_action',action:'like',evidence:'ui_transition',evidence_id:'ev_1',at_ms:at-1000},
      {kind:'object_action',action:'save',evidence:'rolled_back',evidence_id:'ev_2',at_ms:at-500},
      {kind:'object_view',text:'<script>noop</'+'script>',visible_ms:2000,at_ms:at,evidence_id:'ev_3'},
      {kind:'media_progress',playback_ms:4000,played_ms:6000,foreground_ms:7000,at_ms:at,evidence_id:'ev_4'},
      {kind:'link_follow',direction:'outgoing',url:'https://sample.example/b',at_ms:at,evidence_id:'ev_5'},
      {kind:'link_follow',direction:'incoming',source_url:'javascript:alert(1)',at_ms:at,evidence_id:'ev_6'}
    ],next_cursor:'history-2'};
    (async () => {
      w.eval("STATE.tab='channels';STATE.selectedChannel='browser';STATE.showChatConfig=false;" +
        "STATE.rawStreamSource='browser';STATE.rawStreamDays=7;STATE.channels={channels:[{source:'browser',counts:{}}]};renderChannels()");
      assert.equal(find().length,0);
      click('objects');
      assert.equal(find().length,1);
      assert.equal(last().url.searchParams.get('limit'),'30');
      last().respond(list);
      await turn();
      assert.equal(host.querySelectorAll('.browser-object').length,2);
      assert.equal(find().length,1,'no per-item fetch');
      assert.equal(get('img,svg[onload],script,[onerror]'),null);
      assert.equal(get('[data-ch-action="promote-raw"]'),null);
      assert.match(get('.browser-object').textContent,/未点赞/);
      assert.match(get('.browser-object').textContent,/已收藏/);
      assert.match(get('.browser-object').textContent,/1.3 秒/);
      const second = host.querySelectorAll('.browser-object')[1];
      assert.match(second.textContent,/状态未知/);
      assert.match(second.textContent,/结果未确认/);
      assert.doesNotMatch(second.textContent,/已点赞|未点赞/);
      click('object-detail');
      assert.equal(last().url.pathname,'/api/channels/browser/objects/first');
      last().respond(detail);
      await turn();
      assert.match(get('.browser-object-details').textContent,/点赞 · 页面状态已改变/);
      assert.match(get('.browser-object-details').textContent,/收藏后页面恢复原状/);
      assert.match(get('.browser-object-details').textContent,/播放 4 秒 · 媒体进度增加 6 秒/);
      assert.doesNotMatch(get('.browser-object-details').textContent,/前台停留 7 秒/);
      assert.equal(host.querySelectorAll('.browser-object-details a').length,1);
      assert.equal(get('.browser-object-details a').href,'https://sample.example/b');
      assert.equal(get('.browser-object-details script'),null);
      get('[data-history="1"][data-direction="next"]').click();
      assert.equal(last().url.searchParams.get('cursor'),'history-2');
      last().respond({...detail,next_cursor:null});
      await turn();
      get('[data-history="1"][data-direction="back"]').click();
      assert.equal(last().url.searchParams.has('cursor'),false);
      last().respond(detail);
      await turn();
      get('[data-history=""][data-direction="next"]').click();
      assert.equal(last().url.searchParams.get('cursor'),list.next_cursor);
      last().respond({items:[next],next_cursor:null});
      await turn();
      assert.equal(get('.browser-object-details'),null);
      assert.equal(host.querySelectorAll('.browser-object').length,1);
      get('[data-history=""][data-direction="back"]').click();
      assert.equal(last().url.searchParams.has('cursor'),false);
      last().respond(list);
      await turn();
      get('#browserObjectQuery').value='a & b';
      get('#browserObjectDomain').value='sample.example';
      get('#browserObjectFilters').dispatchEvent(new w.Event('submit',{bubbles:true,cancelable:true}));
      assert.equal(last().url.searchParams.get('q'),'a & b');
      assert.equal(last().url.searchParams.get('domain'),'sample.example');
      select('state','saved');
      const old=last();
      select('action','like');
      select('days','30');
      select('sort','attention');
      assert.equal(last().url.searchParams.get('state'),'saved');
      assert.equal(last().url.searchParams.get('action'),'like');
      assert.equal(last().url.searchParams.get('days'),'30');
      assert.equal(last().url.searchParams.get('sort'),'attention');
      assert.ok(old.signal.aborted);
      last().respond({items:[]});
      old.respond(list);
      await turn();
      assert.match(host.textContent,/没有匹配/);
      assert.equal(get('.browser-object'),null);
      click('object-reset');
      assert.equal(last().url.searchParams.has('action'),false);
      last().respond(list);
      await turn();
      click('object-detail');
      last().respond(null);
      await turn();
      assert.ok(get('[role=alert]'));
      assert.doesNotMatch(host.textContent,/River paths/);
      click('object-refresh');
      last().respond(list);
      await turn();
      click('object-detail');
      const late = last();
      click('raw');
      assert.ok(late.signal.aborted);
      late.respond(detail);
      await turn();
      assert.equal(get('.browser-objects'),null);
      click('objects');
      last().respond(list);
      await turn();
      click('object-detail');
      last().respond(detail);
      await turn();
      get('.browser-object-details [data-event-id=ev_1]').click();
      await turn();
      const raw = jobs.findLast(j => j.url.searchParams.get('focus_event_id') === 'ev_1');
      assert.ok(raw,'jump to underlying evidence');
      assert.equal(raw.url.searchParams.has('days'),false);
      assert.equal(w.eval('STATE.browserObjects'),null);
      process.exit(0);
    })().catch(error => { console.error(error); process.exit(1); });
    '''
    subprocess.run(
        ["node", "-e", script], cwd=Path(__file__).resolve().parents[1] / "extensions/browser",
        text=True, input=_render_workbench_html(modular=False), check=True, timeout=20,
    )
