import { afterEach, describe, expect, it, vi } from 'vitest';
import { acceptAi, acceptsAiBatch, aiQueueStatus, flushAi, probeAiReceiver, pruneAi } from '../src/ai_delivery';
import { siteEnabled, StableTurns, type AiBatch } from '../src/ai_observer';
import { type AiPage } from '../src/ai_sites';
import { admissible } from '../src/observations';
import { DEFAULT_SETTINGS, parseSettings } from '../src/types';

const url = 'https://chatgpt.com/c/seed';
const cfg = {...DEFAULT_SETTINGS, aiSites:['chatgpt']};
const sender = {frameId:0, tab:{id:1, url, incognito:false} as chrome.tabs.Tab, url};
const page: AiPage = {
  title:'Synthetic', provider:'chatgpt', session:'seed', incomplete:false,
  turns:[{role:'user',text:'Q',id:'a'}, {role:'assistant',text:'A',id:'b'}],
};
const batch: AiBatch = {
  ...page, turns:page.turns.map((t,index) => ({...t,index,occurrence:0})), host:'chatgpt.com', observed_at:123,
};

function mockQueue() {
  const db: Record<string,unknown> = {};
  vi.stubGlobal('chrome', {storage:{local:{
    get: async () => structuredClone(db), set: async (patch: object) => Object.assign(db,structuredClone(patch)),
  }}});
  return db;
}

afterEach(() => { vi.unstubAllGlobals(); });

describe('AI transcript delivery', () => {
  it.each([
    [403, { detail: 'AI extension approval required' }, 'approval'],
    [403, { detail: 'AI chat capture disabled' }, 'disabled'],
    [423, { detail: 'Capture paused' }, 'paused'],
    [503, { detail: 'AI capture settings unavailable' }, 'unavailable'],
    [404, { ready: true }, 'unsupported'],
    [200, { ready: 'true' }, 'unsupported'],
    [200, { ready: true }, 'ready'],
  ] as const)('checks the write-only route with no page content or credentials %#', async (status, reply, expected) => {
    const request = vi.fn(async (_url: string, _init: RequestInit) => Response.json(reply, { status }));
    vi.stubGlobal('fetch', request);
    expect(await probeAiReceiver(cfg.hubUrl)).toBe(expected);
    expect(request).toHaveBeenCalledExactlyOnceWith(cfg.hubUrl + '/api/v2/ai-chat/capture', {
      method: 'POST', headers: { 'X-RM-AI': 'check' }, redirect: 'error', credentials: 'omit', signal: expect.anything(),
    });
    if (expected === 'ready') return;
    mockQueue();
    await acceptAi(batch, sender, async () => cfg);
    expect(request.mock.calls.every(([, init]) => !init.body)).toBe(true);
    expect((await aiQueueStatus()).issue).toBe(expected);
  });
  it('does not probe off-loopback or mistake unreachable and malformed replies for approval', async () => {
    const request = vi.fn().mockRejectedValueOnce(Error('offline')).mockResolvedValueOnce(new Response('invalid'));
    vi.stubGlobal('fetch', request);
    expect(await probeAiReceiver('https://service.example')).toBe('unsupported');
    expect(request).not.toHaveBeenCalled();
    expect(await probeAiReceiver(cfg.hubUrl)).toBe('offline');
    expect(await probeAiReceiver(cfg.hubUrl)).toBe('unsupported');
  });
  it('separates conversations from generic page observations even with capture off', () => {
    expect(admissible(url, DEFAULT_SETTINGS)).toBe(false);
    expect(admissible('https://chatgpt.com/share/seed', cfg)).toBe(false);
    expect(siteEnabled(url, DEFAULT_SETTINGS)).toBe(false);
    expect(parseSettings({aiSites:'chatgpt'})).toBeNull();
    expect(parseSettings({aiSites:[null]})).toBeNull();
    expect(acceptsAiBatch(batch,sender,cfg)).toBe(true);
    expect(acceptsAiBatch(Object.assign({},batch,{history:true}),sender,cfg)).toBe(false);
    expect(acceptsAiBatch(batch,sender,{...cfg,blockedDomains:['chatgpt.com']})).toBe(false);
    expect(acceptsAiBatch(batch,{...sender,frameId:2},cfg)).toBe(false);
    expect(acceptsAiBatch(batch,{...sender,tab:{...sender.tab,incognito:true}},cfg)).toBe(false);
    expect(acceptsAiBatch({...batch,session:'unrelated'},sender,cfg)).toBe(false);
    expect(acceptsAiBatch({...batch,provider:'kimi'},sender,cfg)).toBe(false);
  });
  it('never treats streaming output or old DOM under a new URL as a final answer', () => {
    const s=new StableTurns();
    const partial={...page,turns:[page.turns[0],{...page.turns[1],pending:true}]};
    expect(s.observe(partial,url,1000)).toEqual([]);
    expect(s.needsSettlement).toBe(true);
    expect(s.observe(partial,url,3000)[0].turns.map(t=>t.text)).toEqual(['Q']);
    expect(s.observe(page,url,3200)).toEqual([]);
    expect(s.observe(page,url,5000)[0].turns.map(t=>t.text)).toEqual(['A']);
    expect(s.needsSettlement).toBe(false);
    const next={...page,session:'next'};
    expect(s.observe(next,url.replace('seed','next'),6000)).toEqual([]);
    expect(s.observe(next,url.replace('seed','next'),9000)).toEqual([]);
    expect(s.needsSettlement).toBe(false);
  });
  it('preserves repeated prompts, chunks long sessions, and settles edits independently', () => {
    const s=new StableTurns();
    const many:AiPage={...page,turns:Array.from({length:50},()=>({role:'user',text:'continue'}))};
    s.observe(many,url,1);
    const sent=s.observe(many,url,1700);
    expect(sent.map(b=>b.turns.length)).toEqual([24,24,2]);
    expect(sent[2].turns[1].occurrence).toBe(49);
    expect(s.observe(many,url,4000)).toEqual([]);
    many.turns.push({role:'assistant',text:'first draft', id:'z'});
    s.observe(many,url,4200);
    many.turns[50].text='final';
    expect(s.observe(many,url,5800)).toEqual([]);
    expect(s.observe(many,url,7500)[0].turns).toEqual([expect.objectContaining({text:'final',index:50})]);
  });
  it('sends no text before approval, deduplicates offline, and retries once', async () => {
    mockQueue();
    const fetch = vi.fn(async (_url:string, _req:RequestInit)=>new Response('',{status:403}));
    vi.stubGlobal('fetch',fetch);
    const settings=async()=>cfg;
    for (const at of [123,789]) {
      expect((await acceptAi({...batch,observed_at:at},sender,settings)).queued).toBe(true);
    }
    expect(fetch.mock.calls.every(([,opts])=>!opts.body)).toBe(true);
    expect(await aiQueueStatus()).toEqual({pending:2,issue:'approval',oldestPendingAt:123});
    fetch.mockImplementation(async (_,opts)=>Response.json(opts.body ? {accepted:2,filtered:0}:{ready:true}));
    await Promise.all([flushAi(settings), flushAi(settings)]);
    expect(fetch.mock.calls.filter(([,opts])=>opts.body)).toHaveLength(1);
    expect(await aiQueueStatus()).toMatchObject({pending:0,issue:''});
    expect(await aiQueueStatus()).not.toHaveProperty('oldestPendingAt');
  });
  it('checks permission again after probing and clears disabled sites', async () => {
    const db=mockQueue();
    let enabled=true;
    const settings=async()=>({...cfg,enabled});
    const fetch=vi.fn(async()=>{enabled=false;return Response.json({ready:true});});
    vi.stubGlobal('fetch',fetch);
    await acceptAi(batch,sender,settings);
    expect(fetch).toHaveBeenCalledTimes(1);
    expect((await aiQueueStatus()).pending).toBe(2);
    await pruneAi({...cfg,aiSites:[]});
    expect(JSON.stringify(db)).not.toContain('Synthetic');
    expect((await aiQueueStatus()).pending).toBe(0);
  });
  it('does not replay a new batch after the owner has paused capture', async () => {
    const db=mockQueue();
    const fetch=vi.fn(async (_url:string, _req:RequestInit)=>new Response('',{status:423}));
    vi.stubGlobal('fetch',fetch);
    expect(await acceptAi(batch,sender,async()=>cfg)).toMatchObject({ok:true,paused:true});
    expect(fetch.mock.calls.every(([,opts])=>!opts.body)).toBe(true);
    expect((await aiQueueStatus()).pending).toBe(0);
    expect(JSON.stringify(db)).not.toContain('Synthetic');
    await flushAi(async()=>cfg);
    expect(fetch).toHaveBeenCalledTimes(1);
  });
  it('rejects remote destinations and keeps corrupted storage intact', async () => {
    const db=mockQueue();
    const fetch=vi.fn();
    vi.stubGlobal('fetch',fetch);
    await acceptAi(batch,sender,async()=>({...cfg,hubUrl:'https://example.org'}));
    expect(fetch).not.toHaveBeenCalled();
    expect((await aiQueueStatus()).issue).toBe('unsupported');
    db.raw_ai_local_queue_v1 = 10;
    expect((await acceptAi(batch,sender,async()=>cfg)).ok).toBe(false);
    expect(db.raw_ai_local_queue_v1).toBe(10);
  });
});

it('requires an independent opt-in for preview pixels, pruning only the pixels on revocation', async () => {
  const db=mockQueue();
  const preview={...batch,turns:[{...batch.turns[0],attachments:1,images:[{position:1,png:'testpixels'}]}]};
  expect(parseSettings({aiImages:'yes'})).toBeNull();
  expect(acceptsAiBatch(preview,sender,cfg)).toBe(false);
  const enabled={...cfg,aiImages:true};
  expect(acceptsAiBatch(preview,sender,enabled)).toBe(true);
  vi.stubGlobal('fetch',vi.fn(async()=>new Response('',{status:403})));
  for (const policyChange of [false,true]) {
    await acceptAi(preview,sender,async()=>enabled);
    expect(JSON.stringify(db)).toContain('testpixels');
    await pruneAi(policyChange ? enabled : cfg,policyChange);
    expect(JSON.stringify(db)).not.toContain('testpixels');
    expect(JSON.stringify(db)).toContain('Synthetic');
  }
});

it('bounds the aggregate preview budget independently of the text budget', () => {
  const s=new StableTurns();
  const photos:AiPage={...page,turns:Array.from({length:8},(_,i)=>({
    id:'photo'+i,role:'user',text:'Example',attachments:2,images:[
      {position:1,png:'a'.repeat(180000)},{position:2,png:'a'.repeat(180000)}],
  }))};
  s.observe(photos,url,1);
  expect(s.observe(photos,url,2000).map(b=>b.turns.length)).toEqual(Array(8).fill(1));
});

it.each(['http://LOCALHOST:8765', 'http://[::1]:8765'])('accepts %s loopback destinations across delivery and pruneAi', async hubUrl => {
  const db = mockQueue();
  const seenUrls: string[] = [];
  vi.stubGlobal('fetch', vi.fn(async (targetUrl: string, init: RequestInit) => {
    seenUrls.push(targetUrl);
    return Response.json(init.body ? { accepted: 2, filtered: 0 } : { ready: true });
  }));
  const loopbackCfg = { ...cfg, hubUrl };
  const res = await acceptAi(batch, sender, async () => loopbackCfg);
  expect(res).toEqual({ ok: true, queued: false });
  expect(seenUrls).toEqual([hubUrl + '/api/v2/ai-chat/capture', hubUrl + '/api/v2/ai-chat/capture']);

  // Legacy unbound queue row pinned against uppercase LOCALHOST / IPv6 [::1] during pruneAi
  db.raw_ai_local_queue_v1 = [{ id: 'legacy-1', batch }];
  await pruneAi({ ...loopbackCfg, hubUrl: 'http://127.0.0.1:8741' }, false, { key: 'settings', previous: loopbackCfg });
  expect((db.raw_ai_local_queue_v1 as Array<{ base?: string }>)[0].base).toBe(hubUrl);
  expect((db.settings as { hubUrl: string }).hubUrl).toBe('http://127.0.0.1:8741');
});

it('reports queued: false when the submitted or coalesced batch is delivered despite unrelated queued entries', async () => {
  const db = mockQueue();
  // Seed unrelated rejected and mismatched-destination entries in the queue.
  db.raw_ai_local_queue_v1 = [
    { id: 'older-rejected', batch: { ...batch, session: 'other', turns: [{ ...batch.turns[0], text: 'bad' }] }, base: cfg.hubUrl, rejected: true },
    { id: 'other-dest', batch: { ...batch, session: 'dest' }, base: 'http://127.0.0.1:8741' },
  ];
  vi.stubGlobal('fetch', vi.fn(async (_u: string, init: RequestInit) =>
    Response.json(init.body ? { accepted: 2, filtered: 0 } : { ready: true })));

  const delivered = await acceptAi(batch, sender, async () => cfg);
  expect(delivered).toEqual({ ok: true, queued: false });
  expect((db.raw_ai_local_queue_v1 as unknown[]).length).toBe(2);

  // Coalesced entry still pending while offline -> queued: true; delivered on retry -> queued: false
  let online = false;
  vi.stubGlobal('fetch', vi.fn(async (_u: string, init: RequestInit) => {
    if (!online) throw new Error('offline');
    return Response.json(init.body ? { accepted: 2, filtered: 0 } : { ready: true });
  }));
  expect(await acceptAi({ ...batch, observed_at: 200 }, sender, async () => cfg)).toEqual({ ok: true, queued: true });
  expect(await acceptAi({ ...batch, observed_at: 250 }, sender, async () => cfg)).toEqual({ ok: true, queued: true });
  online = true;
  expect(await acceptAi({ ...batch, observed_at: 260 }, sender, async () => cfg)).toEqual({ ok: true, queued: false });
  expect((db.raw_ai_local_queue_v1 as unknown[]).length).toBe(2);
});
