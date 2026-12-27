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
          url: new URL(path, w.location.href), signal: options?.signal, body:options?.body,
          respond: (data, status = data ? 200 : 404) => resolve({ok: status === 200, status, json: async () => data}),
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
    const rawJobs = () => jobs.filter(job => job.url.pathname === '/api/channels/source/browser/events');
    const status = () => jobs.findLast(job => job.url.pathname === '/api/channels/status');
    const channels = {channels:[{source:'browser',counts:{},collector_name:'browser_history'}]};
    const turn = () => new Promise(resolve => setImmediate(resolve));
    const at = 1800000000000;
    const record = {
      id:'first', type:'post', title:'River paths', domain:'sample.example', url:'javascript:alert(1)',
      author:'<svg onload=alert(1)>', text:'<img src=x onerror=alert(1)>', browser:'unknown',
      first_seen_ms:at-2000, last_seen_ms:at, history_count:5, attention:{visible_ms:1250,views:2,visits:1},
      relationship:{liked:{value:false, observed_at_ms:at}, saved:{value:true, observed_at_ms:at},
                    noted:{value:true,observed_at_ms:at,note_target:'selection'}},
      last_action:{action:'unlike',evidence:'ui_transition'}
    };
    const next = {
      ...record, id:'second', title:'Different card', type:'comment',
      relationship:{liked:{value:null,observed_at_ms:at}},
      last_action:{action:'like', evidence:'unconfirmed'}
    };
    const quality = {hidden_objects:3, title_only_objects:1,eligible_actions:5,linked_actions:4};
    const list = {items:[record,next],quality,next_cursor:'?page=two&opaque',content_is_untrusted_data:true};
    const detail = {item:record,history:[
      {kind:'object_action',action:'like',evidence:'ui_transition',evidence_id:'ev_1',at_ms:at-1000},
      {kind:'object_action',action:'save',evidence:'rolled_back',evidence_id:'ev_2',at_ms:at-500},
      {kind:'object_view',text:'<script>noop</'+'script>',visible_ms:2000,at_ms:at,evidence_id:'ev_3'},
      {kind:'media_progress',playback_ms:4000,played_ms:6000,foreground_ms:7000,at_ms:at,evidence_id:'ev_4'},
      {kind:'link_follow',direction:'outgoing',url:'https://sample.example/b',at_ms:at,evidence_id:'ev_5'},
      {kind:'link_follow',direction:'incoming',source_url:'javascript:alert(1)',at_ms:at,evidence_id:'ev_6'},
      {kind:'content_note',action:'note',text:'<script>Useful excerpt</'+'script>',note_target:'selection',
       at_ms:at,evidence:'extension_command',evidence_id:'ev_7'}
    ],next_cursor:'history-2'};
    (async () => {
      // A cold #channels/browser should render the clean page directly.
      assert.equal(find().length,0);
      status().respond(channels);
      await turn();
      assert.equal(find().length,1);
      assert.equal(last().url.searchParams.get('limit'),'30');
      assert.equal(rawJobs().length,0);
      assert.equal(get('[data-ch-action=browser-objects]').getAttribute('aria-pressed'),'true');
      assert.ok(get('[data-ch-action=sync-first-party]'));
      assert.equal(get('#rawStreamSearchInput'),null);
      w.reloadAll(false);
      status().respond(channels);
      await turn();
      assert.equal(find().length,1,'late channel status must not cancel the first query');
      last().respond({items:[],quality});
      await turn();
      assert.match(host.textContent,/隐藏 3 项/);
      assert.match(get('.bo-note summary').textContent,/关键词/);
      assert.equal(get('.bo-note').open,false);
      get('.bo-note summary').click();
      assert.match(get('.bo-note').textContent,/5 次内容互动中，4 次可回查/);
      get('#browserObjectQuery').value='Title hint';
      get('#browserObjectFilters').dispatchEvent(new w.Event('submit',{bubbles:true,cancelable:true}));
      assert.equal(last().url.searchParams.get('q'),'Title hint');
      last().respond({items:[{...record,title:'Title hint',type:'page',text:'',quality:{level:'title_only'}}]});
      await turn();
      assert.match(get('.browser-object').textContent,/仅标题/);
      click('object-reset');
      last().respond({items:[{...record,title:'',text:'',type:'page',quality:{level:'action'},
        last_action:{action:'copy_event'},page_url:'https://sample.example/notes'}]});
      await turn();
      assert.match(get('.browser-object').textContent,/复制事件 · \/notes/);
      assert.doesNotMatch(get('.browser-object').textContent,/未获取到正文/);
      get('[data-ch-action=open-config]').click();
      assert.ok(get('#brMinDwell'));
      const configs = () => jobs.filter(j=>j.url.pathname === '/api/channels/browser/config');
      assert.equal(configs().length,1);
      assert.ok(get('#brMinDwell').matches(':disabled'));
      const policy = {blocked_domains:['work.example'],local_only_domains:[],sync_bookmarks:false,
        sync_search_queries:true,min_dwell_ms:0};
      configs()[0].respond({config:policy,revision:'v1'});
      await turn();
      assert.equal(get('#brMinDwell').value,'0');
      get('#brBlocked').value='draft.example';
      get('#brBlocked').dispatchEvent(new w.Event('input',{bubbles:true}));
      w.renderChannels();
      assert.equal(get('#brBlocked').value,'draft.example');
      let confirmations = 0;
      w.confirm=()=>{confirmations++;return false};
      get('[data-ch-action=close-config]').click();
      get('#brBlocked').dispatchEvent(new w.KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true}));
      w.switchTab('channels','window');
      assert.equal(confirmations,3);
      assert.equal(w.eval('STATE.selectedChannel'),'browser');
      assert.equal(get('#brBlocked').value,'draft.example');
      get('[data-ch-action=browser-save]').focus();
      click('save');
      click('save');
      click('check');
      assert.equal(configs().length,2);
      assert.equal(JSON.parse(configs()[1].body).revision,'v1');
      configs()[1].respond({config:{...policy,blocked_domains:['draft.example']},revision:'v2'});
      await turn();
      assert.match(get('#brResult').textContent,/已保存/);
      assert.equal(w.document.activeElement,get('[data-ch-action=browser-save]'));
      w.document.activeElement.dispatchEvent(new w.KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true}));
      assert.equal(confirmations,3);
      assert.equal(w.document.activeElement,get('[data-ch-action=open-config]'));
      assert.ok(get('.browser-object'));
      assert.equal(rawJobs().length,0);
      w.reloadAll(true);
      status().respond(channels);
      await turn();
      const countAtRefresh = find().length;
      assert.equal(countAtRefresh,4);
      last().respond(list);
      await turn();
      assert.equal(host.querySelectorAll('.browser-object').length,2);
      assert.equal(find().length,countAtRefresh,'no per-item fetch');
      assert.equal(rawJobs().length,0);
      assert.equal(get('img,svg[onload],script,[onerror]'),null);
      assert.equal(get('[data-ch-action="promote-raw"]'),null);
      assert.match(get('.browser-object').textContent,/未点赞/);
      assert.match(get('.browser-object').textContent,/已收藏/);
      assert.match(get('.bo-states').textContent,/Note · 对我有用/);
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
      assert.match(get('.browser-object-details').textContent,/Note · 对我有用（选中文字）/);
      assert.match(get('.browser-object-details').textContent,/Useful excerpt/);
      assert.match(get('.browser-object-details').textContent,/播放 4 秒 · 媒体进度增加 6 秒/);
      assert.doesNotMatch(get('.browser-object-details').textContent,/前台停留 7 秒/);
      assert.equal(host.querySelectorAll('.browser-object-details a').length,1);
      assert.equal(get('.browser-object-details a').href,'https://sample.example/b');
      assert.equal(get('.browser-object-details script'),null);
      get('[data-history="1"][data-direction="next"]').click();
      assert.equal(last().url.searchParams.get('cursor'),'history-2');
      last().respond(null,503);
      await turn();
      assert.match(get('[role=alert]').textContent,/历史加载失败/);
      assert.ok(get('.browser-object-details'));
      assert.equal(host.querySelectorAll('.browser-object').length,2);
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
      last().respond(null,500);
      await turn();
      assert.match(get('[role=alert]').textContent,/翻页失败/);
      assert.equal(host.querySelectorAll('.browser-object').length,2);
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
      select('state','noted');
      assert.equal(last().url.searchParams.get('state'),'noted');
      select('action','note');
      assert.equal(last().url.searchParams.get('action'),'note');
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
      last().respond(null,404);
      await turn();
      assert.ok(get('[role=alert]'));
      assert.doesNotMatch(host.textContent,/River paths/);
      click('object-refresh');
      last().respond(list);
      await turn();
      click('object-detail');
      last().respond(detail);
      await turn();
      get('[data-history="1"][data-direction="next"]').click();
      last().respond(null,404);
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
      assert.equal(rawJobs().length,1);
      const rawItem = {id:'ev_1',kind:'page_visit',title:'请稍候...',t_start:at,browser_evidence:{}};
      const rawNote = {id:'ev_7',kind:'content_note',title:'Fixture note',t_start:at,
        privacy_tier:'local_only',browser_evidence:{action:'note',note_target:'selection'}};
      const kinds = {page_visit:1,content_note:1,media_progress:1,
        ...Object.fromEntries(Array.from({length:15},(_,i)=>['kind'+i,i]))};
      const rawMedia = {id:'ev_8',kind:'media_progress',title:'Clip',t_start:at,privacy_tier:'local_only',
        browser_evidence:{playback_ms:1500,content_observed_at_ms:'?',item_published_at_ms:1e30}};
      rawJobs()[0].respond({items:[rawItem,rawNote,rawMedia],by_kind:kinds,by_sub:{First:1,Second:2},total:3});
      await turn();
      assert.match(host.textContent,/请稍候/);
      assert.match(host.textContent,/前台播放 1.5 秒/);
      assert.doesNotMatch(host.textContent,/NaN|Invalid Date/);
      assert.equal(get('#browserRawKind').options.length,19);
      assert.ok(get('[data-ch-action=open-config]'));
      const noteRow=get('.feed-row[data-event-id=ev_7]');
      assert.match(noteRow.textContent,/Note · 对我有用/);
      assert.match(noteRow.textContent,/旧版受限记录/);
      assert.equal(noteRow.querySelector('[data-ch-action=promote-raw], [data-ch-action=toggle-raw-privacy]'),null);
      w.reloadAll(true);
      status().respond(channels);
      await turn();
      assert.equal(rawJobs().length,2,'explicit raw view survives manual refresh');
      click('objects');
      rawJobs()[1].respond({items:[rawItem],total:1});
      last().respond(list);
      await turn();
      click('object-detail');
      last().respond(detail);
      await turn();
      // The source switch used to overwrite the focus override with a 7-day limit.
      w.eval("STATE.rawStreamSource='window'");
      get('.browser-object-details [data-event-id=ev_1]').click();
      await turn();
      const raw = jobs.findLast(j => j.url.searchParams.get('focus_event_id') === 'ev_1');
      assert.ok(raw,'jump to underlying evidence');
      assert.equal(raw.url.searchParams.has('days'),false);
      assert.equal(w.eval('STATE.browserObjects'),null);
      raw.respond({items:[rawItem],total:1});
      await turn();
      assert.ok(get('.feed-row.is-jump-focus'));
      const prior = find().length;
      w.switchTab("today");
      w.switchTab("channels","browser");
      assert.equal(find().length,prior+1);
      assert.equal(rawJobs().length,3);
      assert.doesNotMatch(host.textContent,/请稍候/);
      const pending = last();
      w.switchTab("debug");
      w.setDebugSub("raw");
      assert.ok(pending.signal.aborted);
      assert.ok(w.document.querySelector('#tab-debug-raw-stage #rawStreamSearchInput'));
      assert.equal(find().length,prior+1);
      const debug = w.document.querySelector('#tab-debug-raw-stage');
      rawJobs().at(-1).respond({items:[rawItem],by_kind:kinds,by_sub:{First:1,Second:2},total:1});
      await turn();
      assert.equal(debug.querySelector('#browserRawPrivacy'),null);
      for (const [id, key, value] of [['Kind','kind','page_visit'],
           ['Days','days','30'],['Sub','sub','Second']]) {
        const input = debug.querySelector('#browserRaw'+id);
        input.value=value;
        input.dispatchEvent(new w.Event('change',{bubbles:true}));
        assert.equal(rawJobs().at(-1).url.searchParams.get(key),value);
      }
      rawJobs().at(-1).respond({items:[],by_kind:{},by_sub:{},total:0});
      await turn();
      assert.equal(debug.querySelector('#browserRawKind').value,'page_visit');
      assert.equal(debug.querySelector('#browserRawSub').value,'Second');
      process.exit(0);
    })().catch(error => { console.error(error); process.exit(1); });
    '''
    subprocess.run(
        ["node", "-e", script], cwd=Path(__file__).resolve().parents[1] / "extensions/browser",
        text=True, input=_render_workbench_html(modular=False), check=True, timeout=20,
    )
