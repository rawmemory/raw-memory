import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { AiBatch } from '../src/ai_observer';
import { DEFAULT_SETTINGS } from '../src/types';

const url = 'https://chatgpt.com/c/seed';
const cfg = {...DEFAULT_SETTINGS, aiSites:['chatgpt']};
const settings = async () => cfg;
const sender = {frameId:0, tab:{id:1, url, incognito:false} as chrome.tabs.Tab, url};
const queue = 'raw_ai_local_queue_v1';
const batch = (...texts:string[]): AiBatch => ({
  provider:'chatgpt',session:'seed',title:'Synthetic',host:'chatgpt.com',observed_at:123,incomplete:false,
  turns:texts.map((text,index) => ({role:'user',text,index,occurrence:0,id:'n'+index})),
});
const ready = () => Response.json({ready:true});
const receipt = (n:number) => Response.json({accepted:n,filtered:0});
let db:Record<string,any>;
let bodies:AiBatch[];
let lastSeen:(string|null)[];
let post:(b:AiBatch)=>Promise<Response>;
let probe:()=>Promise<Response>;
const reload = async () => {
  vi.resetModules();
  return import('../src/ai_delivery');
};
beforeEach(() => {
  db = {};
  bodies = [];
  lastSeen = [];
  post = async b => receipt(b.turns.length);
  probe = async () => ready();
  vi.stubGlobal('chrome',{storage:{local:{
    get:async()=>structuredClone(db),
    set:async(patch:object)=>Object.assign(db,structuredClone(patch)),
  }}});
  vi.stubGlobal('fetch',vi.fn(async (_url:string,init:RequestInit)=>{
    if (!init.body) return probe();
    const b=JSON.parse(String(init.body));
    bodies.push(b);
    lastSeen.push(new Headers(init.headers).get('X-RM-AI-Last-Observed'));
    return post(b);
  }));
});
afterEach(()=>vi.unstubAllGlobals());

describe('continuous AI delivery',()=>{
  it('matches Chrome storage objects after key sorting without sorting the conversation',async()=>{
    const q=await reload();
    probe=async()=>{throw Error('offline');};
    const data=batch('first','second');
    await q.acceptAi(data,sender,settings);
    db[queue]=JSON.parse(JSON.stringify(db[queue],(_,v)=>v && typeof v==='object' && !Array.isArray(v)
      ? Object.fromEntries(Object.keys(v).sort().map(k=>[k,v[k]])) : v));
    await q.acceptAi({...data,observed_at:222},sender,settings);
    expect((await q.aiQueueStatus()).pending).toBe(2);
    await q.acceptAi({...data,observed_at:223,turns:[...data.turns].reverse()},sender,settings);
    expect((await q.aiQueueStatus()).pending).toBe(4);
  });

  it('keeps both times when offline snapshots arrive out of order and the worker restarts',async()=>{
    const q=await reload();
    probe=async()=>{throw Error('offline');};
    for (const at of [101,103,100,102]) {
      await q.acceptAi({...batch('A'),observed_at:at},sender,settings);
    }
    expect((await q.aiQueueStatus()).pending).toBe(1);
    probe=async()=>ready();
    await (await reload()).flushAi(settings);
    expect(bodies.map(b=>b.observed_at)).toEqual([100]);
    expect(lastSeen).toEqual(['103']);
  });

  it('keeps the latest repeat even when an earlier receipt is still on the wire',async()=>{
    const q=await reload();
    let release!:()=>void;
    const deferred=new Promise<void>(r=>{release=r;});
    post=async()=>{await deferred;return receipt(1);};
    const first=q.acceptAi(batch('same'),sender,settings);
    await vi.waitFor(()=>expect(bodies).toHaveLength(1));
    const second=q.acceptAi({...batch('same'),observed_at:456},sender,settings);
    await vi.waitFor(()=>expect(db[queue][0].lastSeen).toBe(456));
    release();
    await Promise.all([first,second]);
    expect(lastSeen).toEqual([null,'456']);
    expect((await q.aiQueueStatus()).pending).toBe(0);
  });

  it('drains batches appended during a slow in-flight receipt without waiting for an alarm',async()=>{
    const q=await reload();
    let release!:()=>void;
    const deferred=new Promise<void>(r=>{release=r;});
    post=async()=>{await deferred;return receipt(1);};
    const first=q.acceptAi(batch('first'),sender,settings);
    await vi.waitFor(()=>expect(bodies).toHaveLength(1));
    const second=q.acceptAi(batch('next'),sender,settings);
    await vi.waitFor(()=>expect(db[queue]).toHaveLength(2));
    release();
    await Promise.all([first,second]);
    expect(bodies.map(b=>b.turns[0].text)).toEqual(['first','next']);
    expect((await q.aiQueueStatus()).pending).toBe(0);
  });

  it('preserves A to B to A edits across a worker restart while coalescing adjacent duplicates',async()=>{
    const q=await reload();
    probe=async()=>{throw Error('offline');};
    for (const [index,text] of ['A','A','B','A'].entries()) {
      await q.acceptAi({...batch(text),observed_at:100+index},sender,settings);
    }
    expect(bodies).toHaveLength(0);
    const restarted=await reload();
    expect(await restarted.aiQueueStatus()).toMatchObject({pending:3,issue:'offline'});
    probe=async()=>ready();
    await restarted.flushAi(settings);
    expect(bodies.map(b=>b.turns[0].text)).toEqual(['A','B','A']);
    expect(await (await reload()).aiQueueStatus()).toMatchObject({pending:0,issue:'',lastAckAt:expect.any(Number)});
  });

  it.each([409,413,422])('isolates HTTP %s to the failed row, retries it only on request',async code=>{
    const q=await reload();
    post=async b=>b.turns.some(t=>t.text==='bad') ? new Response('',{status:code}):receipt(b.turns.length);
    await q.acceptAi(batch('first','bad','last'),sender,settings);
    expect(await q.aiQueueStatus()).toMatchObject({pending:1,issue:'invalid',rejected:1});
    expect(db[queue].flatMap((i:any)=>i.batch.turns.map((t:any)=>t.text))).toEqual(['bad']);
    expect(bodies.filter(b=>b.turns.length===1).map(b=>b.turns[0].index)).toEqual([0,1,2]);
    const restarted=await reload();
    bodies.length=0;
    await restarted.acceptAi(batch('fresh'),sender,settings);
    expect(bodies.map(b=>b.turns[0].text)).toEqual(['fresh']);
    post=async()=>receipt(1);
    await restarted.flushAi(settings,true);
    expect(bodies.at(-1)?.turns[0].text).toBe('bad');
    expect(await restarted.aiQueueStatus()).toMatchObject({pending:0,issue:''});
  });

  it('keeps an unacknowledged write across restart and rejects invalid receipts',async()=>{
    const q=await reload();
    post=async()=>{throw Error('lost response');};
    await q.acceptAi(batch('saved once'),sender,settings);
    const restarted=await reload();
    for(const response of [{accepted:0,filtered:0},{accepted:1},{accepted:1,filtered:-1},{accepted:1,filtered:2},{accepted:1,filtered:0.5}]){
      post=async()=>Response.json(response);
      await restarted.flushAi(settings);
      expect((await restarted.aiQueueStatus()).pending).toBe(1);
    }
    post=async()=>Response.json({accepted:1,filtered:1});
    await restarted.flushAi(settings);
    expect(await restarted.aiQueueStatus()).toMatchObject({pending:0,filtered:1});
    expect(JSON.stringify(db)).not.toContain('saved once');
  });

  it('never re-targets queued private messages to another local service',async()=>{
    const q=await reload();
    probe=async()=>new Response('',{status:403});
    await q.acceptAi(batch('private'),sender,settings);
    probe=async()=>ready();
    const restarted=await reload();
    await restarted.flushAi(async()=>({...cfg,hubUrl:'http://localhost:8741'}));
    expect(bodies).toHaveLength(0);
    expect(await restarted.aiQueueStatus()).toMatchObject({pending:1,issue:'destination'});
    await restarted.flushAi(settings);
    expect(bodies).toHaveLength(1);
  });

  it('never sends stale preview bytes when domain policy changes during a probe',async()=>{
    const q=await reload();
    const data=batch('safe text');
    data.turns[0].images=[{position:1,png:'private-pixels'}];
    const opts={...cfg,aiImages:true};
    let changed=false;
    probe=async()=>{
      if (!changed) {changed=true; await q.pruneAi(opts,true);}
      return ready();
    };
    await q.acceptAi(data,sender,async()=>opts);
    await q.flushAi(async()=>opts);
    expect(JSON.stringify(bodies)).not.toContain('private-pixels');
    expect(bodies).toHaveLength(1);
    expect(bodies[0].incomplete).toBe(true);
  });
});


it('does not drop a prior offline batch or forward new rows when two sends meet a privacy pause',async()=>{
  const q=await reload();
  probe=async()=>{throw Error('offline');};
  await q.acceptAi(batch('prior'),sender,settings);
  probe=async()=>new Response('',{status:423});
  const current=await Promise.all(['paused1','paused2'].map(s=>q.acceptAi(batch(s),sender,settings)));
  expect(current.every(result=>result.paused)).toBe(true);
  expect(JSON.stringify(db)).not.toMatch(/paused[12]/);
  expect((await q.aiQueueStatus()).pending).toBe(1);
  probe=async()=>ready();
  await (await reload()).flushAi(settings);
  expect(bodies.map(b=>b.turns[0].text)).toEqual(['prior']);
});

it('does not overwrite a duplicate queue identity or leak any of its contents',async()=>{
  const q=await reload();
  db[queue]=[{id:'dup',batch:batch('one')},{id:'dup',batch:batch('two')}];
  const original=structuredClone(db[queue]);
  await q.flushAi(settings);
  expect(db[queue]).toEqual(original);
  expect(bodies).toHaveLength(0);
  expect((await q.aiQueueStatus()).issue).toBe('storage');
});

it('rejects structurally invalid new packets before they can poison the spool',async()=>{
  const q=await reload();
  expect((await q.acceptAi({...batch('invalid'),observed_at:NaN},sender,settings)).ok).toBe(false);
  await q.acceptAi(batch('valid'),sender,settings);
  expect(bodies.map(b=>b.turns[0].text)).toEqual(['valid']);
});

it('pins a pre-upgrade batch before settings switch and preserves the queue on write failure',async()=>{
  const q=await reload();
  db[queue]=[{id:'legacy',batch:batch('before')}];
  await q.pruneAi({...cfg,hubUrl:'http://localhost:8741'},false,{key:'settings',previous:cfg});
  await q.flushAi(async()=>({...cfg,hubUrl:'http://127.0.0.1:8741'}));
  expect(bodies).toHaveLength(0);
  const set=chrome.storage.local.set;
  chrome.storage.local.set=vi.fn(async items=>{
    if (queue in items) throw Error('quota');
    Object.assign(db,items);
  });
  expect((await q.acceptAi(batch('after'),sender,settings)).ok).toBe(false);
  chrome.storage.local.set=set;
  const restarted=await reload();
  expect(await restarted.aiQueueStatus()).toMatchObject({pending:1,writeFailedAt:expect.any(Number)});
  await restarted.flushAi(settings);
  expect(bodies.map(b=>b.turns[0].text)).toEqual(['before']);
});

it('never forwards an old unbound snapshot to a new endpoint during a flush',async()=>{
  const q=await reload();
  db[queue]=[{id:'first',batch:batch('one')},{id:'second',batch:batch('two')}];
  let next=cfg;
  post=async()=>{
    await q.pruneAi({...cfg,hubUrl:'http://localhost:8741'},false,{key:'settings',previous:cfg});
    next={...cfg,hubUrl:'http://localhost:8741'};
    return receipt(1);
  };
  await q.flushAi(async()=>next);
  await q.flushAi(async()=>next);
  expect(bodies.map(b=>b.turns[0].text)).toEqual(['one']);
  expect(db[queue].every((i:any)=>i.base===cfg.hubUrl)).toBe(true);
});

it('never lets an old endpoint pause discard an observation for another destination',async()=>{
  const q=await reload();
  const next=async()=>({...cfg,hubUrl:'http://localhost:8741'});
  let release!:()=>void;
  const deferred=new Promise<void>(r=>{release=r;});
  probe=async()=>{await deferred;return new Response('',{status:423});};
  const old=q.acceptAi(batch('old'),sender,settings);
  await vi.waitFor(()=>expect(fetch).toHaveBeenCalledTimes(1));
  const current=q.acceptAi(batch('current'),sender,next);
  await vi.waitFor(()=>expect(db[queue]).toHaveLength(2));
  probe=async()=>ready();
  release();
  expect((await old).paused).toBe(true);
  expect((await current).paused).not.toBe(true);
  await q.flushAi(next);
  expect(bodies.map(b=>b.turns[0].text)).toEqual(['current']);
});

it('keeps a durable discard fence if storage fails while removing a paused batch',async()=>{
  const q=await reload();
  const set=chrome.storage.local.set;
  probe=async()=>{
    chrome.storage.local.set=vi.fn(async items=>{
      if (queue in items) throw Error('cannot remove');
      Object.assign(db,items);
    });
    return new Response('',{status:423});
  };
  expect((await q.acceptAi(batch('paused data'),sender,settings)).ok).toBe(false);
  expect((await q.aiQueueStatus()).issue).toBe('storage');
  chrome.storage.local.set=set;
  probe=async()=>ready();
  const restarted=await reload();
  await restarted.flushAi(settings);
  expect(bodies).toHaveLength(0);
  expect(JSON.stringify(db)).not.toContain('paused data');
});

it('retains the last edit across shifts of a rendered pair without native IDs',async()=>{
  const q=await reload();
  probe=async()=>{throw Error('offline');};
  for (const [n,text] of ['A','B','A'].entries()) {
    const b=batch(text);
    b.turns[0]={...b.turns[0],id:undefined,pair:'0123456789abcdef',index:n%2};
    await q.acceptAi({...b,observed_at:456+n},sender,settings);
  }
  expect((await q.aiQueueStatus()).pending).toBe(3);
});

it('commits queue revocation before history maintenance, and serializes concurrent settings changes',async()=>{
  const key='context_hub_settings_v1';
  db[key]=cfg;
  db[queue]=[{id:'one',batch:batch('private')}];
  db.raw_ai_history_job_v1='damaged';
  let listener!:(msg:unknown,sender:unknown,resolve:(value:unknown)=>void)=>void;
  const runtime={
    id:'synthetic',
    getURL:(p:string)=>`chrome-extension://synthetic/${p}`,
    onMessage:{addListener:(cb:typeof listener)=>{listener=cb;}},
  };
  Object.assign(chrome,{runtime,alarms:{get:async()=>({})}});
  vi.resetModules();
  const history=await import('../src/ai_history_sync');
  const broken=vi.spyOn(history.HistorySync.prototype,'settingsChanged').mockRejectedValue(Error('broken'));
  await import('../src/background');
  const run=(msg:object)=>new Promise(resolve=>listener(msg,{id:'synthetic',url:'chrome-extension://synthetic/popup.html'},resolve));
  try {
    await Promise.all([
      run({type:'SAVE_CONFIG',patch:{aiSites:[]}}),
      run({type:'SAVE_CONFIG',patch:{browserLabel:'new'}}),
      run({type:'BLOCK_DOMAIN',domain:'private.example'}),
      run({type:'BLOCK_DOMAIN',domain:'other.example'}),
    ]);
    expect(broken).toHaveBeenCalled();
    expect(db[key].aiSites).toEqual([]);
    expect(db[key].browserLabel).toBe('new');
    expect(db[key].blockedDomains).toEqual(['other.example','private.example']);
    expect(db[queue]).toEqual([]);
    expect(bodies).toHaveLength(0);
  } finally {broken.mockRestore();}
});

it('never lets corrupt AI queue, health, or history checkpoints block opt-out, BLOCK_DOMAIN, or AI site revocation', async () => {
  const key = 'context_hub_settings_v1';
  const healthKey = 'raw_ai_delivery_health_v1';
  db[key] = cfg;
  // Malformed queue (duplicate IDs containing private text), malformed health, and corrupt history checkpoint.
  db[queue] = [
    { id: 'dup', batch: batch('revoked secret text 1') },
    { id: 'dup', batch: batch('revoked secret text 2') },
  ];
  db[healthKey] = { lastAckAt: -5, issue: 42 };
  db.raw_ai_history_v1 = { version: 1, phase: 'reading', entries: 'corrupt' };
  db.raw_ai_history_v1_kimi = 'corrupt-kimi';

  const clearedAlarms: string[] = [];
  let listener!: (msg: unknown, sender: unknown, resolve: (value: unknown) => void) => void;
  const runtime = {
    id: 'synthetic',
    getURL: (p: string) => `chrome-extension://synthetic/${p}`,
    onMessage: { addListener: (cb: typeof listener) => { listener = cb; } },
  };
  Object.assign(chrome, {
    runtime,
    alarms: {
      get: async () => ({}),
      clear: vi.fn(async (name: string) => { clearedAlarms.push(name); return true; }),
    },
    storage: {
      local: chrome.storage.local,
      session: {
        get: async () => ({}),
        set: async () => {},
        remove: async () => {},
      },
    },
  });
  vi.resetModules();
  await import('../src/background');
  const run = (msg: object) => new Promise<Record<string, unknown>>(resolve =>
    listener(msg, { id: 'synthetic', url: 'chrome-extension://synthetic/popup.html' }, v => resolve(v as Record<string, unknown>)),
  );

  // 1. Disabling collection must succeed even with corrupt queue, health, and history checkpoints.
  const disableRes = await run({ type: 'SAVE_CONFIG', patch: { enabled: false } });
  expect(disableRes.error).toBeUndefined();
  expect((disableRes.settings as { enabled: boolean }).enabled).toBe(false);
  expect(db[key].enabled).toBe(false);
  expect(db[queue]).toEqual([]);
  expect(db[healthKey]).toEqual({});
  // Corrupt payloads quarantined safely without retaining revoked conversation text.
  expect(db[queue + '.corrupt']).toMatchObject({ type: 'array', length: 2 });
  expect(JSON.stringify(db[queue + '.corrupt'])).not.toContain('revoked secret text');
  expect(db[healthKey + '.corrupt']).toMatchObject({ type: 'object', value: { lastAckAt: -5, issue: 42 } });
  expect(clearedAlarms).toContain('raw_ai_history_watch');
  expect(clearedAlarms).toContain('raw_ai_history_watch_kimi');

  // 2. Corrupt health alone + BLOCK_DOMAIN must succeed.
  db[healthKey] = 'broken-again';
  const blockRes = await run({ type: 'BLOCK_DOMAIN', domain: 'sensitive.example' });
  expect(blockRes.ok).toBe(true);
  expect(db[key].blockedDomains).toEqual(['sensitive.example']);
  expect(db[healthKey]).toEqual({});

  // 3. Corrupt queue primitive + AI site revocation must succeed.
  db[queue] = 10;
  const revokeRes = await run({ type: 'SAVE_CONFIG', patch: { aiSites: [] } });
  expect(revokeRes.error).toBeUndefined();
  expect(db[key].aiSites).toEqual([]);
  expect(db[queue]).toEqual([]);
  expect(db[queue + '.corrupt']).toMatchObject({ type: 'number', sample: '10' });
});

it('still persists SETTINGS_KEY under quota pressure when quarantining corrupt AI queue/health', async () => {
  const q = await reload();
  db[queue] = 'corrupt-queue';
  db.raw_ai_delivery_health_v1 = 'corrupt-health';
  const origSet = chrome.storage.local.set;
  let attempts = 0;
  chrome.storage.local.set = vi.fn(async (items: Record<string, unknown>) => {
    attempts++;
    if ('raw_ai_local_queue_v1.corrupt' in items || 'raw_ai_delivery_health_v1.corrupt' in items) {
      throw new Error('QUOTA_BYTES quota exceeded');
    }
    Object.assign(db, structuredClone(items));
  }) as typeof origSet;
  const optOut = { ...cfg, enabled: false };
  await q.pruneAi(optOut, false, { key: 'context_hub_settings_v1', previous: cfg });
  expect(attempts).toBeGreaterThanOrEqual(2);
  expect(db.context_hub_settings_v1).toEqual(optOut);
  expect(db[queue]).toEqual([]);
  expect(db.raw_ai_delivery_health_v1).toEqual({});
});
