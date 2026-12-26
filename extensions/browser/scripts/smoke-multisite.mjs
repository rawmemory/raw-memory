/** Offline integration check for the built content and service worker bundles.
 * Run after npm run build. --all adds four more sites. No profile, external
 * pages or live hub are used. RM_TEST_HISTORY_TARGET may specify a throwaway
 * test Workbench on loopback for actual receipts. */
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {setTimeout as sleep} from 'node:timers/promises';
import {JSDOM} from 'jsdom';

const content = await readFile(new URL('../dist/content.js', import.meta.url), 'utf8');
const id = 'f'.repeat(32);
const extension = 'chrome-extension://' + id + '/';
const popup = {id, url:extension + 'popup.html'};
const target = process.env.RM_TEST_HISTORY_TARGET;
if (target) assert.match(target, /^http:\/\/127\.0\.0\.1:\d{4,5}$/);
const hubUrl = target || 'http://127.0.0.1:8765';
const agent = '1234567890123456';
const avatar = 'https://example.test/profile/user-avatar.png';
const sites = {
  kimi: {
    host:'www.kimi.com', path:'/chat/',
    sessions:['a'.repeat(20), 'b'.repeat(20)],
    profile:'<div class="user-profile-trigger"><img class="user-avatar" src="' + avatar + '"></div>',
    list:'<div class="next-sidebar-history-list">',
    link:(s,current) => '<div class="next-sidebar-history-item' + (s === current ? ' is-active' : '') +
      '" data-chat-drag-id="' + s + '"><a class="next-sidebar-history-item__link" href="/chat/' + s +
      '">Fixture title</a></div>',
    pair:(_,i) => '<div class="chat-content-item chat-content-item-user" data-archer-id="' +
      ('u' + i).padEnd(20,'x') + '">Same prompt</div><div class="chat-content-item chat-content-item-assistant" ' +
      'data-archer-id="' + ('r' + i).padEnd(20,'x') + '">Reply ' + i + '</div>',
  },
  qwen: {
    host:'www.qianwen.com', path:'/chat/',
    sessions:['c'.repeat(32), 'd'.repeat(32)],
    profile:'<div class="bg-pc-sidebar"><img class="object-cover" src="' + avatar + '"></div>',
    list:'<div class="sider-scrollbar">',
    link:s => '<div data-session-id="' + s + '">Fixture title</div>',
    pair:(_,i) => {
      const key = 'a'.repeat(32) + '-fixture' + i;
      return '<div data-chat-list-key="' + key + '" data-chat-list-index="' + i +
        '"><div class="chat-round" data-chat="' + key + '"><div data-chat-question-wrap="' + key +
        '">Same prompt</div><div data-chat-answers-wrap="' + key + '"><div class="answer-common-card">' +
        '<div class="thinkingContent-test"><div class="qk-markdown">Trace</div></div>' +
        '<div class="qk-markdown">Reply ' + i + '</div></div></div></div></div>';
    },
  },
  yuanbao: {
    host:'yuanbao.tencent.com', path:'/chat/' + agent + '/',
    sessions:['aaaaaaaa-aaaa-4444-aaaa-aaaaaaaaaaaa', 'bbbbbbbb-bbbb-4444-bbbb-bbbbbbbbbbbb'],
    profile:'<div class="yb-common-nav__ft__avatar"><img src="' + avatar + '"></div>',
    list:'<div class="yb-recent-conv-list">',
    link:s => '<div class="yb-recent-conv-list__item" data-conversation-id="' + s +
      '" dt-agent-id="' + agent + '" dt-cid="' + s + '">Fixture title</div>',
    pair:(s,i) => ['human','ai'].map((role,j) => {
      const n = 2 * i + j + 1;
      return '<div class="agent-chat__list__item agent-chat__list__item--' + role + '" data-conv-id="' +
        s + '_' + n + '" data-conv-idx="' + n + '" data-conv-speaker="' + role + '">' +
        (j ? 'Reply ' + i : 'Same prompt') + '</div>';
    }).join(''),
  },
};
if (process.argv.includes('--all')) {
  const sessions = ['aaaaaaaaaaaaaaaa','bbbbbbbbbbbbbbbb'];
  const link = s => '<a class="conversation-item" href="' + sites[site].path + s + '">Fixture title</a>';
  const native = (user,assistant) => (_,i) =>
    '<div ' + user + ' data-message-id="u' + i + '" data-created-at="170000000' + i + '">Same prompt</div>' +
    '<div ' + assistant + ' data-message-id="r' + i + '">Reply ' + i + '</div>';
  Object.assign(sites,{
    doubao:{
      host:'www.doubao.com',path:'/chat/',sessions,link,
      profile:'<img data-testid="chat_header_avatar_button" src="' + avatar + '">',
      list:'<div data-testid="flow_chat_sidebar"><div data-testid="chat_list_wrapper">',
      close:'</div></div>',pair:native('data-testid="send_message"','data-testid="receive_message"'),
    },
    'gemini-web':{
      host:'gemini.google.com',path:'/app/',sessions,link,
      profile:'<img class="mavatar-image" src="' + avatar + '">',
      list:'<conversations-list>',close:'</conversations-list>',
      pair:(_,i) => '<infinite-scroller><div id="' + String(i).padStart(16,'0') + '">' +
        '<user-query>Same prompt</user-query><model-response>Reply ' + i + '</model-response></div></infinite-scroller>',
    },
    'deepseek-web':{
      host:'chat.deepseek.com',path:'/a/chat/s/',sessions,link,
      list:'<nav>',close:'</nav>',pair:native('class="ds-user-message"','class="ds-assistant-message"'),
    },
    'claude-web':{
      host:'claude.ai',path:'/chat/',sessions,link,
      list:'<nav>',close:'</nav>',pair:native('data-testid="user-message"','data-testid="assistant-message"'),
    },
  });
}
const db = {context_hub_settings_v1:{enabled:true,hubUrl,blockedDomains:[],aiSites:Object.keys(sites)}};
function storage(data) {
  return {
    async get(k) { return {[k]:structuredClone(data[k])}; },
    async set(patch) { Object.assign(data,structuredClone(patch)); },
    async remove(k) { delete data[k]; },
  };
}
const pages = new Map(), reads = [], posts = [], unexpected = [];
let site, background, rejectOnce;
let nextTab = 1;
const send = (msg,sender) => new Promise(resolve => background(msg,sender,resolve));
const control = (action,provider=site) =>
  send({type:'AI_HISTORY_CONTROL',site:provider,action,tabId:1,automatic:false},popup);
const address = session => 'https://' + sites[site].host + sites[site].path + session;

// Speed up the simulated page only. Let jsdom dispatch and cancel timers
// normally, and use the same rate for elapsed-time checks and delays.
function speedUpPage(win) {
  const rate = 8;
  const epoch = win.Date.now(), start = win.performance.now();
  const schedule = win.setTimeout.bind(win);
  win.Date.now = () => epoch + Math.floor((win.performance.now() - start) * rate);
  win.setTimeout = (fn,ms=0,...args) => schedule(fn,Math.ceil(ms / rate),...args);
}

function fixture(tab) {
  const {sessions,profile='',list,close='</div>',link,pair} = sites[site];
  const full=site==='kimi' && tab.url==='https://www.kimi.com/chat/history';
  const session = full ? sessions[0] : sessions.find(s => address(s) === tab.url);
  assert(session, 'unexpected destination ' + tab.url);
  const sidebar = '<aside class="yb-nav__content" style="overflow-y:auto">' + profile + list +
    link(sessions[0],session) + (tab.active || session !== sessions[0] ? link(sessions[1],session) : '') +
    close + '</aside>';
  const surface = site === 'qwen' ? ' data-session-switch-state="ready" data-session-id="' + session + '"' : '';
  const transcript = tab.active ? '' : '<section style="overflow-y:auto">' +
    pair(session,session === sessions[0] ? 1 : 0) + '</section>';
  const inventory = full ? '<div class="history"><div class="group-list-container">'+
    sessions.map(s=>'<div class="history-item-container"><a class="history-link" href="/chat/'+s+
      '?chat_enter_method=history">Earlier</a></div>').join('')+'</div></div>' : '';
  const html = '<!doctype html><title>Fixture title</title>' + sidebar + inventory + '<main' + surface + '>' +
    transcript + '<a href="/chat/cccccccccccccccccccc">Body link</a>' +
    '<form><div role="textbox" contenteditable>Draft</div></form></main>';
  const dom = new JSDOM(html,{url:tab.url,runScripts:'outside-only',pretendToBeVisual:true});
  const win = dom.window, listeners = [];
  speedUpPage(win);
  // Opposite directions are needed to discover the second link and to read
  // the older pair in the first conversation.
  if (!tab.active && session === sessions[0]) {
    const aside = win.document.querySelector('aside');
    let navOffset = 0;
    Object.defineProperties(aside,{
      clientHeight:{value:100},scrollHeight:{value:180},
      scrollTop:{get:()=>navOffset,set:n=>{
        if (n > 0 && !navOffset) aside.querySelector('a,[data-session-id],[data-conversation-id]')
          .closest('.next-sidebar-history-item,[data-session-id],[data-conversation-id],a.conversation-item')
          .insertAdjacentHTML('afterend',link(sessions[1],session));
        navOffset = n;
      }},
    });
    const pane = win.document.querySelector('main section');
    let offset = 75;
    Object.defineProperties(pane,{
      clientHeight:{value:100},scrollHeight:{value:175},
      scrollTop:{get:()=>offset,set:n=>{
        offset = n;
        if (n === 0) pane.innerHTML = pair(session,0) + pair(session,1);
      }},
    });
  }
  Object.defineProperty(win.crypto,'subtle',{value:crypto.subtle});
  win.TextEncoder = TextEncoder;
  win.fetch = async () => { unexpected.push('page fetch'); throw Error('offline'); };
  win.chrome = {storage:{onChanged:{addListener(){}}},runtime:{id,
    onMessage:{addListener:f=>listeners.push(f)},
    sendMessage:msg=>{
      if (msg.type === 'SAVE_AI_TURNS' || (msg.type === 'AI_HISTORY_CHECK' && msg.site !== site)) {
        unexpected.push(msg.type);
      }
      return send(msg,{id,url:tab.url,tab,frameId:0,documentLifecycle:'active',documentId:'doc-' + tab.id});
    },
  }};
  win.eval(content);
  return {tab,dom,listeners,session};
}

const localFetch = globalThis.fetch;
globalThis.fetch = async (url,init) => {
  assert.equal(url,hubUrl + '/api/v2/ai-chat/capture');
  assert.equal(init.credentials,'omit');
  assert.equal(init.redirect,'error');
  const sendLocal = () => localFetch(url, {...init, headers:{...init.headers,Origin:extension.slice(0,-1)}});
  if (!init.body) return target ? sendLocal() : Response.json({ready:true});
  const batch = JSON.parse(init.body);
  posts.push(batch);
  const refused = rejectOnce && batch.session === sites[site].sessions[1];
  if (refused) rejectOnce = false;
  else if (target) return sendLocal();
  return Response.json({accepted:refused ? 0 : batch.turns.length,filtered:0});
};
globalThis.chrome = {
  storage:{local:storage(db),session:storage({})},
  runtime:{id,getURL:path=>extension+path,onMessage:{addListener:f=>{background=f;}}},
  alarms:{async get(){return {};},async create(){},async clear(){}},
  idle:{setDetectionInterval(){},async queryState(){return 'active';}},
  windows:{async getLastFocused(){return {focused:true,id:1};}},
  tabs:{
    async create(opts) {
      assert.deepEqual(opts,{active:false,url:'about:blank'});
      const tab = {...opts,id:++nextTab,incognito:false,status:'complete'};
      pages.set(tab.id,{tab});
      return tab;
    },
    async get(n) { return pages.get(n)?.tab; },
    async update(n,{url}) {
      assert(n > 1 && pages.get(n).tab.url === 'about:blank');
      const tab = {...pages.get(n).tab,url};
      pages.set(n,fixture(tab));
      return tab;
    },
    async remove(n) {
      if (n === 1) unexpected.push('close user tab');
      pages.get(n)?.dom?.window.close();
      pages.delete(n);
    },
    async sendMessage(n,msg,options) {
      assert.deepEqual(options,{frameId:0});
      assert.equal(msg.site,site);
      assert.equal(n === 1,msg.mode === 'scope');
      const {listeners,session} = pages.get(n);
      if (msg.mode === 'read') reads.push(session);
      return new Promise((resolve,reject)=>{
        if (!listeners.some(f=>f(msg,{id,url:extension+'background.js'},resolve)===true)) reject(Error('No handler'));
      });
    },
  },
};

async function sync(action,failed) {
  const accepted = await control(action);
  assert.equal(accepted.ok,true,JSON.stringify(accepted));
  for (let i=0;i<450;i++) {
    await sleep(100);
    const {status} = await control('status');
    if (['reading','discovering'].includes(status.phase)) continue;
    assert.equal(status.phase,'done',JSON.stringify(status));
    assert.equal(status.found,2);
    assert.equal(status.scanned,true);
    assert.equal(status.failed,failed,JSON.stringify(status));
    assert.equal(status.saved,2-failed);
    assert.equal(status.messages,failed ? 4 : 6);
    assert.equal(status.undated,['doubao','deepseek-web','claude-web'].includes(site)
      ? status.messages / 2 : status.messages);
    if (failed) assert.equal(status.errors.invalid,1);
    assert.equal(status.pending + status.partial,0);
    assert.equal(status.automatic,false);
    assert.doesNotMatch(JSON.stringify(db),/Fixture title|Same prompt|Reply|Draft|Trace|user-avatar/);
    assert.deepEqual(unexpected,[]);
    assert.deepEqual([...pages.keys()],[1]);
    return;
  }
  throw Error('Timed out: ' + site + ' ' + action);
}

await import('../dist/background.js');
try {
  for (site of Object.keys(sites)) {
    const {host,sessions:[first,second]} = sites[site];
    pages.set(1,fixture({id:1,active:true,url:address(first),incognito:false}));
    reads.length = posts.length = 0;
    rejectOnce = true;
    assert.equal((await control('status')).status.phase,'off');
    await sync('start',1);
    assert.deepEqual(reads,[first,second]);
    assert.deepEqual(posts.map(p=>p.session),[first,second]);
    await sync('retry',0);
    assert.deepEqual(reads,[first,second,second]);
    assert.deepEqual(posts.map(p=>p.session),[first,second,second]);
    for (const {turns,session,provider,host:source,history} of posts) {
      assert.deepEqual([provider,source,history],[site,host,true]);
      const expected = [['user','Same prompt'],['assistant','Reply 0']];
      if (session === first) expected.push(['user','Same prompt'],['assistant','Reply 1']);
      assert.deepEqual(turns.map(t=>[t.role,t.text]),expected);
      for (const [i,t] of turns.entries()) {
        assert.equal(t.index,i);
        if (site === 'yuanbao') assert.equal(t.rendered_index,i);
        else if (site === 'kimi' || site === 'qwen') assert(t.rendered_key);
        else if (site === 'gemini-web') assert(t.pair);
        else {
          assert(t.id);
          assert.equal(t.at,t.role === 'user' ? (1700000000 + i / 2)*1000 : undefined);
        }
      }
    }
    await sync('rescan',0);
    assert.deepEqual(reads.slice(3),[first,second]);
    assert.equal(posts.length,3);
    assert.equal((await control('status','chatgpt')).status.phase,'off');
    const profile = pages.get(1).dom.window.document.querySelector('aside img');
    if (profile) {
      profile.src = 'https://example.test/profile/another-account.png';
      const changed = await control('refresh');
      assert.equal(changed.ok,false);
      assert.equal(changed.error,'account');
      assert.equal(posts.length,3);
    }
    pages.get(1).dom.window.close();
    pages.delete(1);
    console.log(site,'PASS: 2 sessions, 6 turns, retried one rejected receipt, no duplicate writes on rescan');
  }
  for (const provider of Object.keys(sites)) {
    assert.equal((await control('status',provider)).status.saved,2);
    assert.equal((await control('stop',provider)).status.phase,'off');
    assert.equal((await control('status',provider)).status.found,0);
  }
  assert.equal(Object.keys(db).filter(k=>k.startsWith('raw_ai_history_v1')).length,0);
  console.log('PASS: independent checkpoints and cleanup');
} finally {
  for (const p of pages.values()) p.dom?.window.close();
}
