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

function fixture() {
  const db:Record<string, unknown> = {};
  const storage = {get:async(k:string)=>({[k]:structuredClone(db[k])}),
    set:async(p:object)=>Object.assign(db,structuredClone(p)),remove:async(k:string)=>{delete db[k];}};
  const worker = new HistoryWorker(getSettings);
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
  return {worker,state,tabs,db,body};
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
