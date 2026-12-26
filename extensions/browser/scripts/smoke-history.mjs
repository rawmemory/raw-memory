/** Exercise both built bundles together. Chrome APIs and pages are synthetic.
 * Default runs offline. The optional loopback target is a throwaway test app. */
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {setTimeout as sleep} from 'node:timers/promises';
import {JSDOM} from 'jsdom';

// --extended adds two overlap paths and a project that appears on page two.
const extended = process.argv.includes('--extended');
const target = process.env.RM_TEST_HISTORY_TARGET;
if (target) assert.match(target, /^http:\/\/127\.0\.0\.1:\d{4,5}$/);
const base = target || 'http://127.0.0.1:8765';
const home = 'https://chatgpt.com/';
const id = 'f'.repeat(32);
const extension = 'chrome-extension://' + id + '/';
const content = await readFile(new URL('../dist/content.js', import.meta.url),'utf8');
const db = {context_hub_settings_v1:{enabled:true,hubUrl:base,blockedDomains:[],aiSites:['chatgpt']}};
const storage = {
  async get(k){return {[k]:structuredClone(db[k])};},
  async set(patch){Object.assign(db,structuredClone(patch));},
  async remove(k){delete db[k];},
};
const pages=new Map();
const reads=[];
const posts=[];
let background;
let revision=0;
let nextTab=1;
function send(message,sender) {
  return new Promise(resolve=>background(message,sender,resolve));
}
function control(action){
  return send({type:'AI_HISTORY_CONTROL',action,tabId:1,extended},{id,url:extension+'popup.html'});
}

function fixture(tab) {
  const session = new URL(tab.url).pathname.split('/').at(-1);
  const ids=extended?['first']:['first','second',...(revision?['third']:[])];
  const links=ids.map(key=>'<a href="/c/'+key+'">Fixture</a>').join('');
  const pairs=session==='first'?1+revision:1;
  const transcript=Array.from({length:pairs},(_,i)=>
    '<div data-virtualized-turn><div data-talvt-turn-state="complete">' +
    '<div data-accepted-prompt-id="prompt-'+i+'"><div data-user-message-bubble="true">Prompt '+i+'</div></div>' +
    '<div data-chatgpt-assistant-response data-final-response><div data-response-body="answer-'+i+'">Reply '+i+'</div></div>' +
    '</div></div>').join('');
  const html='<!doctype html><html data-theme-user-id="example-user" data-theme-account-id="example-workspace">' +
    '<head><title>Local fixture</title></head><body><aside><nav data-app-action-sidebar-scroll>'+links+'</nav></aside>' +
    '<main>'+(session?transcript:'')+'<form><div role="textbox" contenteditable>Draft</div></form></main></body></html>';
  const dom=new JSDOM(html,{url:tab.url,runScripts:'outside-only',pretendToBeVisual:true});
  const listeners=[];
  const win=dom.window;
  Object.defineProperty(win.crypto,'subtle',{value:crypto.subtle});
  win.TextEncoder=TextEncoder;
  win.chrome={storage:{onChanged:{addListener(){}}},runtime:{id,onMessage:{addListener:f=>listeners.push(f)},
    sendMessage:message=>send(message,{id,url:tab.url,frameId:0,tab,documentLifecycle:'active',documentId:'doc-'+tab.id})}};
  if (extended) {
    if (tab.url===home+'settings/archived-chats') {
      win.document.querySelector('main').innerHTML='<input><a href="/c/second">Historical</a>';
    }
    win.TextDecoder=TextDecoder;
    win.fetch=async (raw,init)=>{
      const u=new URL(raw);
      assert.equal(u.origin,'https://chatgpt.com');
      assert.equal(init.method,'GET');
      assert.equal(init.credentials,'same-origin');
      assert.equal(init.headers,undefined);
      const rev=1700000000;
      if (u.pathname==='/backend-api/conversations') {
        const archived=u.searchParams.get('is_archived')==='true';
        return Response.json({items:archived?[{id:'second',is_archived:true,update_time:rev}]
          :[{id:'first',update_time:rev+revision}]});
      }
      if (u.pathname.endsWith('/snorlax/sidebar')) return Response.json({items:[{gizmo:{gizmo:{id:'g-test'}}}]});
      assert.equal(u.pathname,'/backend-api/gizmos/g-test/conversations');
      return Response.json(u.searchParams.get('cursor')==='0'
        ? {items:[{id:'first',update_time:rev+revision}],cursor:'more'}
        : {items:revision?[{id:'third',update_time:rev}]:[],cursor:null});
    };
  }
  win.eval(content);
  return {dom,listeners,tab};
}
const localFetch=globalThis.fetch;
globalThis.fetch=async (url,init)=>{
  assert.equal(url,base+'/api/v2/ai-chat/capture');
  assert.equal(init.credentials,'omit');
  assert.equal(init.redirect,'error');
  const body=init.body?JSON.parse(init.body):null;
  if (body) {
    assert.equal(body.history,true);
    assert(!JSON.stringify(body).includes('Draft'));
    posts.push([body.session,body.turns.length]);
  }
  if (target) return localFetch(url,{...init,headers:{...init.headers,Origin:extension.slice(0,-1)}});
  return Response.json(body?{accepted:body.turns.length,filtered:0}:{ready:true});
};
globalThis.chrome={
  storage:{local:storage,session:storage},
  runtime:{id,getURL:path=>extension+path,onMessage:{addListener:f=>{background=f;}}},
  alarms:{async get(){return {};},async create(){},async clear(){}},
  idle:{setDetectionInterval(){},async queryState(){return 'active';}},
  windows:{async getLastFocused(){return {focused:true,id:1};}},
  tabs:{
    async create(opts){
      assert.deepEqual(opts,{active:false,url:'about:blank'});
      const tab={...opts,id:++nextTab,incognito:false,status:'complete'};
      pages.set(tab.id,{tab});
      return tab;
    },
    async get(n) {return pages.get(n)?.tab;},
    async update(n,{url}){
      assert(n>1);
      const tab={...pages.get(n).tab,url};
      if (url.startsWith(home+'c/')) reads.push(url.slice((home+'c/').length));
      pages.set(n,fixture(tab));
      return tab;
    },
    async remove(n) {
      assert(n>1);
      pages.get(n)?.dom?.window.close();
      pages.delete(n);
    },
    async sendMessage(n,msg,options) {
      assert.deepEqual(options,{frameId:0});
      return new Promise((resolve,reject)=>{
        const callbacks=pages.get(n).listeners;
        if (!callbacks.some(f=>f(msg,{id,url:extension+'background.js'},resolve)===true)) {
          reject(Error('No content handler'));
        }
      });
    },
  }
};
async function sync(action,expected) {
  const accepted=await control(action);
  assert.equal(accepted.ok,true,accepted.error);
  for (let i=0;i<450;i++) {
    await sleep(100);
    const {status}=await control('status');
    if (['reading','discovering'].includes(status.phase)) continue;
    assert.equal(status.phase,'done',JSON.stringify(status));
    assert.equal(status.saved,expected[0]);
    assert.equal(status.messages,expected[1]);
    assert.equal(status.undated,status.messages);
    assert.equal(status.pending+status.failed+status.partial,0);
    assert(status.scanned);
    if (extended) {
      assert.deepEqual(status.sources,{sidebar:'visible',normal:'complete',archived:'complete',project:'complete'});
      assert.equal(status.additional,expected[0]-1);
      assert.equal(status.skipped,expected[2]);
      assert.deepEqual(status.counts,{sidebar:1,normal:1,archived:1,project:revision+1});
      assert.equal(status.reason,'');
    }
    assert(!/Prompt|Reply|Local fixture|example-user|example-workspace/.test(JSON.stringify(db)));
    console.log(action, status.saved,'sessions',status.messages,'messages');
    return;
  }
  throw Error('Sync did not finish');
}

await import('../dist/background.js');
pages.set(1,fixture({id:1,active:true,url:home,incognito:false}));
try {
  await sync('start',[2,4,0]);
  assert.deepEqual(posts,[['first',2],['second',2]]);
  revision++;
  await sync('refresh',[3,8,1]);
  assert.deepEqual(posts.slice(2),[['first',4],['third',2]]);
  await sync('refresh',[3,8,3]);
  if (extended) {
    assert.deepEqual(reads,['first','second','first','third']);
    await sync('rescan',[3,8,0]);
    assert.equal(reads.length,7);
    console.log('PASS incremental check skipped all unchanged conversations, forced review reopened all three');
  }
  assert.equal(posts.length,4);
  assert.equal(pages.size,1);
  assert.equal((await control('stop')).status.phase,'off');
  assert(!('raw_ai_history_v1' in db));
  console.log('PASS repeated check made no new writes, stopped and cleared progress');
} finally {
  for(const p of pages.values()) p.dom?.window.close();
}
