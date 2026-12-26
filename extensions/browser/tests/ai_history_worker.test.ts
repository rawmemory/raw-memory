import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { HistoryWorker } from '../src/ai_history_worker';
import { HISTORY_KEY, HOME } from '../src/ai_history';
import { DEFAULT_SETTINGS } from '../src/types';

const id = 'f'.repeat(32);
const popup = {id,url:'chrome-extension://'+id+'/popup.html'};
const scope = 'a'.repeat(64);
const cfg = {...DEFAULT_SETTINGS, enabled:true, aiSites:['chatgpt']};
const getSettings = async () => cfg;
const action = {action:'start' as const,tabId:1};

beforeEach(async()=>{
  if (!crypto.subtle) vi.stubGlobal('crypto',(await vi.importActual<{webcrypto:Crypto}>('node:crypto')).webcrypto);
});
afterEach(()=>{vi.unstubAllGlobals()});

function fixture(settingsFn: () => Promise<typeof cfg> = getSettings) {
  const db:Record<string, unknown> = {};
  const storage = {get:async(k:string)=>({[k]:structuredClone(db[k])}),
    set:async(p:object)=>Object.assign(db,structuredClone(p)),remove:async(k:string)=>{delete db[k];}};
  const worker = new HistoryWorker(settingsFn);
  const state = {revoke:false, revokeWhileListing:false, switchAccount:false, takeOver:false, paused:false};
  const page = {id:2,active:false,incognito:false,status:'complete',url:'about:blank'};
  const tabs = {
    get:vi.fn(async (i:number)=> i===1?{id:i,active:true,url:HOME,incognito:false}:page),
    create:vi.fn(async ()=>{page.url='about:blank'; return page}),
    update:vi.fn(async(_:number,p:{url:string})=>{page.url=p.url;return page}),
    remove:vi.fn(async()=>{}),
    sendMessage:vi.fn(async (i:number,msg:{mode:string;lease?:string})=>{
      if (msg.mode==='scope') return {ok:true,scope};
      expect(await worker.managed(i)).toBe(true);
      const sender:chrome.runtime.MessageSender={id,frameId:0,tab:page as chrome.tabs.Tab,url:page.url};
      expect((await worker.heartbeat({lease:'stale'},sender)).ok).toBe(false);
      expect((await worker.heartbeat(msg,{...sender,frameId:1})).ok).toBe(false);
      expect((await worker.heartbeat(msg,{...sender,url:HOME+'other'})).ok).toBe(false);
      if (msg.mode==='list') {
        const items=[{path:'/c/first'}];
        if (state.revokeWhileListing) state.revoke = true;
        const progress = await worker.heartbeat({...msg,items},sender);
        if (!progress.ok) return progress;
        return {ok:true,result:{exhausted:true,reason:'',items}};
      }
      if (state.takeOver) page.active=true;
      if (state.switchAccount) return {ok:false,error:'account'};
      return {ok:true,result:{provider:'chatgpt',session:'first',title:'Fixture',incomplete:false,
        turns:[{role:'user',id:'q',text:'Question'},{role:'assistant',id:'a',text:'Answer'}]}};
    }),
  };
  vi.stubGlobal('chrome',{runtime:{id,getURL:(path:string)=>'chrome-extension://'+id+'/'+path},tabs,
    storage:{local:storage,session:storage},alarms:{create:vi.fn(),clear:vi.fn()}});
  const body:unknown[]=[];
  vi.stubGlobal('fetch',async(url:string,init:RequestInit)=>{
    expect(url).toBe(cfg.hubUrl+'/api/v2/ai-chat/capture');
    expect(init).toMatchObject({credentials:'omit',redirect:'error'});
    if (state.revoke) return Response.json({},{status:403});
    if (state.paused) return Response.json({},{status:423});
    if (init.body) body.push(JSON.parse(String(init.body)));
    return Response.json(init.body?{accepted:2,filtered:0}:{ready:true});
  });
  return {worker,state,tabs,db,body,page};
}

it('only the popup can grant a sync, only an approved workbench can receive history',async()=>{
  const {worker,state,tabs,body}=fixture();
  for(const sender of [{...popup,tab:{id:1} as chrome.tabs.Tab},{...popup,id:'other'},{...popup,url:HOME}]) {
    expect((await worker.control(action,sender)).ok).toBe(false);
  }
  expect(tabs.get).not.toHaveBeenCalled();
  state.revoke=true;
  expect(await worker.control(action,popup)).toMatchObject({ok:false,error:'approval'});
  state.revoke=false;state.paused=true;
  expect(await worker.control(action,popup)).toMatchObject({ok:false,error:'privacy'});
  expect(tabs.create).not.toHaveBeenCalled();
  expect(body).toEqual([]);
});

it('restricts automation to owned tabs and sends no titles or text to persistent storage',async()=>{
  const {worker,tabs,db,body}=fixture();
  expect((await worker.control(action,popup)).ok).toBe(true);
  await worker.sync.idle();
  expect((await worker.sync.control('status')).status).toMatchObject({phase:'done',saved:1,messages:2,undated:2});
  expect(tabs.update.mock.calls).toEqual([[2,{url:HOME}],[2,{url:HOME+'c/first'}]]);
  expect(tabs.remove.mock.calls).toEqual([[2],[2]]);
  expect(body).toMatchObject([{history:true,session:'first',turns:[{index:0},{index:1}]}]);
  expect(JSON.stringify(db)).not.toMatch(/Question|Answer|Fixture/);
  await worker.control({action:'stop'},popup);
  expect(db[HISTORY_KEY]).toBeUndefined();
});

it.each(['switchAccount','takeOver'] as const)('stops on %s and keeps any user-controlled tab',async flag=>{
  const {worker,state,tabs,body}=fixture();
  state[flag]=true;
  await worker.control(action,popup);
  await worker.sync.idle();
  expect((await worker.sync.control('status')).status).toMatchObject({phase:'blocked',pending:1,
    reason:flag==='takeOver'?'interrupted':'account'});
  expect(body).toEqual([]);
  if (flag==='takeOver') expect(tabs.remove.mock.calls).toEqual([[2]]);
});

it('does not persist newly discovered paths after approval is revoked',async()=>{
  const {worker,state,db,body}=fixture();
  state.revokeWhileListing=true;
  await worker.control(action,popup);
  await worker.sync.idle();
  expect((await worker.sync.control('status')).status).toMatchObject({phase:'blocked',reason:'approval',found:0});
  expect(JSON.stringify(db)).not.toContain('/c/first');
  expect(body).toEqual([]);
});

it('never probes an arbitrary destination',async()=>{
  const {tabs}=fixture();
  const worker=new HistoryWorker(async()=>({...cfg,hubUrl:'https://example.org'}));
  expect(await worker.control(action,popup)).toMatchObject({ok:false,error:'disabled'});
  expect(tabs.create).not.toHaveBeenCalled();
});

it.each([
  ['login', 'https://auth.openai.com/authorize?state=1'],
  ['changed', 'https://chatgpt.com/c/first?redirect=1'],
] as const)('closes managed background tab on remote site redirect (%s) and clears session lease', async (expectedReason, redirectedUrl) => {
  const { worker, tabs, db, page } = fixture();
  tabs.update.mockImplementation(async (_id: number, patch: { url: string }) => {
    page.url = patch.url === HOME ? HOME : redirectedUrl;
    return page;
  });
  await worker.control(action, popup);
  await worker.sync.idle();
  expect((await worker.sync.control('status')).status).toMatchObject({ phase: 'blocked', reason: expectedReason });
  // Both discovery tab and redirected read tab must be closed; zero leaked tabs.
  expect(tabs.remove.mock.calls).toEqual([[2], [2]]);
  expect(await worker.managed(2)).toBe(false);
  expect(db.raw_ai_history_tab_v1).toBeUndefined();
});

it.each([
  { active: true, incognito: false },
  { active: false, incognito: true },
])('closes newly created about:blank tab if tabs.create returns mismatched state (%j)', async mismatch => {
  const { worker, tabs } = fixture();
  tabs.create.mockResolvedValueOnce({ id: 99, status: 'complete', url: 'about:blank', ...mismatch });
  await worker.control(action, popup);
  await worker.sync.idle();
  expect((await worker.sync.control('status')).status).toMatchObject({ phase: 'blocked', reason: 'tab' });
  expect(tabs.remove).toHaveBeenCalledWith(99);
});

it('keeps a stale session-storage lease tab open if URL no longer matches after worker restart', async () => {
  const { worker, tabs, db } = fixture();
  db.raw_ai_history_tab_v1 = { id: 55, url: HOME + 'c/old', key: 'stale-key' };
  tabs.get.mockResolvedValueOnce({ id: 55, active: false, incognito: false, url: 'https://user-site.example/' });
  await worker.cancel();
  expect(tabs.remove).not.toHaveBeenCalled();
  expect(db.raw_ai_history_tab_v1).toBeUndefined();
});

it('clears per-site 1-minute alarm on done(automatic:false), pause, non-offline blocked, startup, and onAlarm, while keeping it armed for automatic/offline', async () => {
  const { worker, state, db } = fixture();
  const alarms = chrome.alarms as unknown as { create: ReturnType<typeof vi.fn>; clear: ReturnType<typeof vi.fn> };

  // Rejected start must never arm an alarm.
  state.revoke = true;
  expect(await worker.control(action, popup)).toMatchObject({ ok: false, error: 'approval' });
  expect(alarms.create).not.toHaveBeenCalled();
  state.revoke = false;

  // One-shot start (automatic: false) arms alarm while active, then clears on done.
  expect((await worker.control(action, popup)).ok).toBe(true);
  await worker.sync.idle();
  expect(alarms.create).toHaveBeenCalledWith(worker.alarm, { periodInMinutes: 1 });
  expect(alarms.clear).toHaveBeenCalledWith(worker.alarm);

  // Automatic start keeps alarm armed after done.
  alarms.create.mockClear();
  alarms.clear.mockClear();
  expect((await worker.control({ ...action, automatic: true }, popup)).ok).toBe(true);
  await worker.sync.idle();
  expect(alarms.create).toHaveBeenCalledWith(worker.alarm, { periodInMinutes: 1 });
  expect(alarms.clear).not.toHaveBeenCalled();

  // Pausing clears the alarm.
  expect((await worker.control({ action: 'pause' }, popup)).ok).toBe(true);
  expect(alarms.clear).toHaveBeenCalledWith(worker.alarm);

  // Non-offline blocked (account mismatch) clears the alarm.
  alarms.clear.mockClear();
  state.switchAccount = true;
  expect((await worker.control({ action: 'rescan', tabId: 1, automatic: true }, popup)).ok).toBe(true);
  await worker.sync.idle();
  expect((await worker.sync.control('status')).status).toMatchObject({ phase: 'blocked', reason: 'account' });
  expect(alarms.clear).toHaveBeenCalledWith(worker.alarm);
  state.switchAccount = false;

  // Offline blocked keeps the alarm armed for automatic retry.
  await worker.control({ action: 'stop' }, popup);
  alarms.create.mockClear();
  alarms.clear.mockClear();
  let calls = 0;
  vi.stubGlobal('fetch', async (_u: string, init: RequestInit) => {
    calls++;
    if (init.body) return new Response('', { status: 503 });
    return Response.json({ ready: true });
  });
  expect((await worker.control(action, popup)).ok).toBe(true);
  await worker.sync.idle();
  expect((await worker.sync.control('status')).status).toMatchObject({ phase: 'blocked', reason: 'offline' });
  expect(calls).toBeGreaterThan(0);
  expect(alarms.clear).not.toHaveBeenCalled();

  // startup() and onAlarm() clear stale alarms for paused/done(manual)/corrupt jobs.
  alarms.create.mockClear();
  alarms.clear.mockClear();
  db[HISTORY_KEY] = { ...(db[HISTORY_KEY] as object), phase: 'done', automatic: false, reason: '' };
  await new HistoryWorker(getSettings).startup();
  expect(alarms.create).not.toHaveBeenCalled();
  expect(alarms.clear).toHaveBeenCalledWith(worker.alarm);

  alarms.clear.mockClear();
  db[HISTORY_KEY] = 'corrupt-checkpoint';
  await new HistoryWorker(getSettings).onAlarm().catch(() => {});
  expect(alarms.clear).toHaveBeenCalledWith(worker.alarm);
});

it('enforces the shared 10 MiB chrome.storage.local quota buffer in HistoryWorker.store()', async () => {
  const { worker, db } = fixture();
  const MiB = 1024 * 1024;
  const KiB = 1024;
  // Fill storage to within 128 KiB of QUOTA_BYTES - RESERVED (256 KiB).
  db.context_hub_event_spool_v1 = 's'.repeat(10 * MiB - 256 * KiB - 64);
  const local = chrome.storage.local as unknown as Record<string, unknown>;
  local.QUOTA_BYTES = 10 * MiB;
  local.getBytesInUse = vi.fn(async (k: string | null) => {
    const size = (key: string) => key in db ? key.length + JSON.stringify(db[key]).length : 0;
    return k ? size(k) : Object.keys(db).reduce((n, key) => n + size(key), 0);
  });

  const res = await worker.control(action, popup);
  expect(res).toMatchObject({ ok: false, error: 'storage', status: { phase: 'blocked', reason: 'storage' } });
  expect(db[HISTORY_KEY]).toBeUndefined();
  expect(chrome.alarms.clear).toHaveBeenCalledWith(worker.alarm);
});

it.each(['http://LOCALHOST:8765', 'http://[::1]:8765'])('runs history sync cleanly against %s loopback hubUrl', async hubUrl => {
  const customCfg = { ...cfg, hubUrl };
  const { worker, tabs, body } = fixture(async () => customCfg);
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    expect(url).toBe(hubUrl + '/api/v2/ai-chat/capture');
    if (init.body) body.push(JSON.parse(String(init.body)));
    return Response.json(init.body ? { accepted: 2, filtered: 0 } : { ready: true });
  });
  expect((await worker.control(action, popup)).ok).toBe(true);
  await worker.sync.idle();
  expect((await worker.sync.control('status')).status).toMatchObject({ phase: 'done', saved: 1 });
  expect(tabs.remove.mock.calls).toEqual([[2], [2]]);
  expect(body).toHaveLength(1);
});
