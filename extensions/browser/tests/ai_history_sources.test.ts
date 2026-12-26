// @vitest-environment-options {"url":"https://chatgpt.com/"}
import { afterEach, expect, it, vi } from 'vitest';
import { discoverSources } from '../src/ai_history_sources';
import type { Listing } from '../src/ai_history';

const active = async () => true;
const noop = async () => {};
const page = (items: unknown[], rest = {}) => Response.json({items,...rest});
const project = (id:string) => ({gizmo:{gizmo:{id}}});
const normal = '/backend-api/conversations';
const index = '/backend-api/gizmos/snorlax/sidebar';

function simulate(pages: Response[]) {
  return vi.fn(async (_url:string,_opts:RequestInit) => {
    const reply = pages.shift();
    if (!reply) throw Error('unexpected call');
    return reply;
  });
}

afterEach(()=>{
  history.replaceState(null,'','/');
  document.body.replaceChildren();
  vi.useRealTimers();
});

it('enumerates ordinary, archived and both levels of project pages, including overlaps', async()=>{
  const replies = simulate([
    page([{id:'one',update_time:1704067200,title:'sensitive title'}],{total:2}),
    page([{id:'two',update_time:'2024-01-01T01:00:00.000001+01:00'}],{offset:1,total:2}),
    page([{id:'old',is_archived:true,update_time:'1704067200000'}]),
    page([project('g-alpha')],{cursor:1}),
    page([project('g-alpha'),project('g-beta')],{cursor:null}),
    page([{id:'one'},{id:'two',update_time:1704067201}],{cursor:'a=+b/c&x=y'}),
    page([{id:'newer',update_time:1704067200123}],{cursor:null}),
    page([{id:'newer'},{id:'only-in-beta',update_time:1704067200.125}],{cursor:null}),
  ]);
  const progress: Listing[] = [];
  const result = await discoverSources(document,active,async rows=>{progress.push(...rows);},replies,noop);
  expect(result.sources).toEqual({normal:'complete',archived:'complete',project:'complete'});
  expect(result.items).toEqual([
    {path:'/c/one',revision:1704067200000,sources:['normal','project']},
    // conflicting revisions must force verification
    {path:'/c/two',revisionConflict:true,sources:['normal','project']},
    {path:'/c/old',revision:1704067200000,sources:['archived']},
    {path:'/c/newer',revision:1704067200123,sources:['project']},
    {path:'/c/only-in-beta',revision:1704067200125,sources:['project']},
  ]);
  expect(progress.map(x=>x.path)).toEqual(result.items.map(x=>x.path));
  expect(JSON.stringify({result,progress})).not.toMatch(/sensitive|alpha|beta"\s*,\s*"gizmo|cursor|title/);
  expect(replies).toHaveBeenCalledTimes(8);
  const urls = replies.mock.calls.map(([raw,opts])=>{
    const url = new URL(raw);
    expect(url.origin).toBe('https://chatgpt.com');
    expect(opts).toMatchObject({method:'GET',credentials:'same-origin',mode:'same-origin',
      cache:'no-store',redirect:'error',referrerPolicy:'no-referrer'});
    expect(opts.headers).toBeUndefined();
    expect(opts.signal).toBeTruthy();
    return url;
  });
  expect(urls.map(u=>u.pathname)).toEqual([normal,normal,normal,index,index,
    '/backend-api/gizmos/g-alpha/conversations','/backend-api/gizmos/g-alpha/conversations',
    '/backend-api/gizmos/g-beta/conversations']);
  expect(urls.slice(0,3).map(u=>[u.searchParams.get('offset'),u.searchParams.get('is_archived')]))
    .toEqual([['0','false'],['1','false'],['0','true']]);
  expect(urls[4].searchParams.get('cursor')).toBe('1');
  expect(urls[6].searchParams.get('cursor')).toBe('a=+b/c&x=y');
  expect(urls[6].searchParams.has('x')).toBe(false);
});

it.each([429,503])('suspends the whole job after HTTP %i and keeps earlier progress', async status=>{
  const progress=vi.fn(noop);
  const replies=simulate([page([{id:'one'}],{total:3}),new Response('',{status})]);
  await expect(discoverSources(document,active,progress,replies,noop)).rejects.toThrow('backoff');
  expect(replies).toHaveBeenCalledTimes(2);
  expect(progress).toHaveBeenCalledExactlyOnceWith([{path:'/c/one',sources:['normal']}]);
});

it.each([401,403])('stops all network access on HTTP %i, retaining only confirmed pages', async status=>{
  const replies = simulate([page([{id:'one'}],{total:3}),new Response('',{status})]);
  const result = await discoverSources(document,active,noop,replies,noop);
  expect(replies).toHaveBeenCalledTimes(2);
  expect(result).toEqual({items:[{path:'/c/one',sources:['normal']}],
    sources:{normal:'partial',archived:'unavailable',project:'unavailable'}});
});

it('never treats all empty successful responses as evidence of an empty account',async()=>{
  const replies=simulate([page([],{total:0}),page([],{total:0}),page([])]);
  const result=await discoverSources(document,active,noop,replies,noop);
  expect(result.sources).toEqual({normal:'unavailable',archived:'unavailable',project:'unavailable'});
});

it('flags an empty ordinary list despite a rendered sidebar and keeps other sources',async()=>{
  document.body.innerHTML='<nav data-app-action-sidebar-scroll><a href="/c/one"></a></nav>';
  const replies=simulate([page([]),page([{id:'old'}]),page([])]);
  expect((await discoverSources(document,active,noop,replies,noop)).sources.normal).toBe('partial');
});

it('handles malformed or private rows conservatively without following supplied URLs',async()=>{
  const replies=simulate([
    page([null,{}, {id:123},{id:'../../bad'},{id:'bad?mode=temporary'},{id:'login'},
      {id:'one',is_temporary_chat:true},{id:'hidden',is_visible:false},{id:'other',is_archived:true},
      {id:'ok',update_time:'2024-01-01T00:00:00',url:'https://example.org/ignored'},
      {id:'undated',update_time:'2100-01-01T00:00:00Z'}]),
    new Response('<html>failure</html>',{headers:{'content-type':'text/html'}}),
    page([project('g-evil/../../foo'),project('g-ok')]),page([{id:'shared',is_share:true}]),
  ]);
  const result=await discoverSources(document,active,noop,replies,noop);
  expect(result).toEqual({items:[
    {path:'/c/ok',sources:['normal']},{path:'/c/undated',sources:['normal']},
  ],sources:{normal:'partial',archived:'unavailable',project:'partial'}});
  expect(replies).toHaveBeenCalledTimes(4);
  expect(replies.mock.calls[3][0]).toContain('/gizmos/g-ok/conversations');
});

it('detects stalled offsets, truncated replies and repeated project cursors',async()=>{
  const replies=simulate([
    page([{id:'one'}],{total:2}),page([{id:'one'}],{total:3}),
    page([],{total:4}),page([project('g-one')],{cursor:1}),page([project('g-two')],{cursor:1}),
    page([{id:'two'}],{cursor:'0'}),page([{id:'three'}]),
  ]);
  const result=await discoverSources(document,active,noop,replies,noop);
  expect(result.sources).toEqual({normal:'partial',archived:'partial',project:'partial'});
  expect(result.items.map(i=>i.path)).toEqual(['/c/one','/c/two','/c/three']);
  expect(replies).toHaveBeenCalledTimes(7);
});

it('stops before reporting progress if the managed tab loses approval or changes account',async()=>{
  const replies=simulate([page([{id:'one'}])]);
  const progress=vi.fn(noop);
  const check=vi.fn(active).mockResolvedValueOnce(true).mockRejectedValueOnce(Error('account'));
  await expect(discoverSources(document,check,progress,replies,noop)).rejects.toThrow('account');
  expect(progress).not.toHaveBeenCalled();
  expect(replies).toHaveBeenCalledTimes(1);
  await expect(discoverSources(document,async()=>false,progress,replies,noop)).rejects.toThrow('cancelled');
  expect(replies).toHaveBeenCalledTimes(1);
});

it('propagates progress authorization failures instead of treating them as network errors', async()=>{
  const replies=simulate([page([{id:'one'}])]);
  await expect(discoverSources(document,active,async()=>{throw Error('privacy');},replies,noop)).rejects.toThrow('privacy');
  expect(replies).toHaveBeenCalledTimes(1);
});

it('fails closed outside the dedicated homepage and in a temporary view',async()=>{
  const replies=simulate([]);
  history.replaceState(null,'','/c/other');
  await expect(discoverSources(document,active,noop,replies,noop)).rejects.toThrow('changed');
  history.replaceState(null,'','/');
  document.body.innerHTML='<div data-temporary-chat="true"></div>';
  await expect(discoverSources(document,active,noop,replies,noop)).rejects.toThrow('changed');
  expect(replies).not.toHaveBeenCalled();
});

it('aborts a slow request and prevents subsequent requests',async()=>{
  vi.useFakeTimers();
  const slow=vi.fn(async (_url:string,init:RequestInit) => new Promise<Response>((_,reject)=>{
    init.signal!.addEventListener('abort',()=>reject(Error('timeout')));
  }));
  const result=discoverSources(document,active,noop,slow,noop);
  await vi.advanceTimersByTimeAsync(10_001);
  expect((await result).sources.normal).toBe('unavailable');
  expect(slow).toHaveBeenCalledTimes(1);
});

it('bounds total time across all sources and does not use returned metadata after cancellation',async()=>{
  vi.useFakeTimers();
  const replies=simulate([page([{id:'one'}],{total:2})]);
  const result=await discoverSources(document,active,noop,replies,async()=>{vi.setSystemTime(Date.now()+91_000);});
  expect(replies).toHaveBeenCalledTimes(1);
  expect(result.sources).toEqual({normal:'partial',archived:'unavailable',project:'unavailable'});
});

it('rejects oversized untrusted lists even without Content-Length',async()=>{
  const replies=simulate([page([{id:'one',title:'x'.repeat(2_100_000)}]),page([{id:'old'}]),page([])]);
  const result=await discoverSources(document,active,noop,replies,noop);
  expect(result.sources.normal).toBe('unavailable');
  expect(result.items.map(i=>i.path)).toEqual(['/c/old']);
});
