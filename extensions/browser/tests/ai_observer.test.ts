// @vitest-environment-options {"url":"https://chatgpt.com/c/sample"}
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { monitorAiPage, StableTurns, type AiBatch } from '../src/ai_observer';
import { DEFAULT_SETTINGS } from '../src/types';

const settings = {...DEFAULT_SETTINGS, aiSites:['chatgpt']};
const config = {settings, incognito:false, historyManaged:false};
const prompt = (id:string) => '<article data-message-id="' + id +
  '" data-message-author-role="user">Prompt ' + id + '</article>';
const answer = '<article data-message-id="reply" data-message-author-role="assistant">Answer</article>';
const advance = (ms:number) => vi.advanceTimersByTimeAsync(ms);
const many = Array.from({length:50}, (_,i) => prompt('id' + i)).join('');
const leaf = () => document.querySelector('main')!;

let changed: () => void;
let configure: () => Promise<unknown>;
let save: (batch:AiBatch) => Promise<unknown>;
let sent: AiBatch[];
beforeEach(() => {
  vi.useFakeTimers();
  history.replaceState(null, '', '/c/sample');
  document.body.innerHTML = '<main>' + prompt('ask') + '</main><textarea>Unsent draft</textarea>';
  sent = [];
  configure = async () => config;
  save = async () => ({ok:true});
  vi.stubGlobal('chrome', {
    storage:{onChanged:{addListener:(handler:Function) => {
      changed = () => handler({context_hub_settings_v1:{}},'local');
    }}},
    runtime:{sendMessage:({type,batch}:{type:string;batch:AiBatch}) => {
      if (type === 'GET_CONFIG') return configure();
      if (type !== 'SAVE_AI_TURNS') throw Error('unexpected channel');
      sent.push(batch);
      return save(batch);
    }},
  });
});

afterEach(async () => {
  configure = async () => ({...config, incognito:true});
  changed();
  await advance(0);
  vi.clearAllTimers();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  document.body.replaceChildren();
  document.title = '';
});

describe('continuous AI observation', () => {
  it('starts on an already open session only after site opt-in and stops on revocation', async () => {
    const off = () => Promise.resolve({ ...config, settings: { ...settings, aiSites: [] } });
    configure = off;
    const read = vi.spyOn(document, 'querySelectorAll');
    const status = monitorAiPage();
    await advance(35000);
    expect(read).not.toHaveBeenCalled();
    expect(status().state).toBe('disabled');
    expect(sent).toHaveLength(0);
    configure = async () => config;
    changed();
    await advance(3200);
    expect(status().state).toBe('saved');
    expect(sent[0].turns.map(turn => turn.text)).toEqual(['Prompt ask']);
    configure = off;
    changed();
    await advance(0);
    read.mockClear();
    leaf().insertAdjacentHTML('beforeend', answer);
    await advance(35000);
    expect(read).not.toHaveBeenCalled();
    expect(status().state).toBe('disabled');
    expect(sent).toHaveLength(1);
    read.mockRestore();
  });

  it('recovers a worker that failed on initial configuration without any page activity', async () => {
    let attempts = 0;
    configure = async () => {
      if (++attempts === 1) throw Error('worker unavailable');
      return attempts === 2 ? undefined : config;
    };
    const status = monitorAiPage();
    await advance(2900);
    expect(status().state).toBe('error');
    expect(sent).toHaveLength(0);
    await advance(2100);
    expect(attempts).toBe(3);
    expect(status().state).toBe('saved');
    expect(sent[0].turns.map(t=>t.text)).toEqual(['Prompt ask']);
    expect(JSON.stringify(sent)).not.toContain('draft');
  });

  it.each([{incognito:true},{historyManaged:true},{settings:{...settings,enabled:false}}])(
    'does not retry an explicit capture restriction %j', async restriction => {
      configure = vi.fn(async () => ({...config,...restriction}));
      const status = monitorAiPage();
      await advance(65000);
      expect(configure).toHaveBeenCalledTimes(1);
      expect(status().state).toBe('disabled');
      expect(sent).toHaveLength(0);
    });

  it('does not use a delayed permission after a configuration timeout and a newer denial', async () => {
    let release!: (result: object) => void;
    configure = () => new Promise(resolve => {release = resolve;});
    const status = monitorAiPage();
    configure = async () => ({...config, incognito:true});
    await advance(11000);
    release(config);
    await advance(3000);
    expect(status().state).toBe('disabled');
    expect(sent).toHaveLength(0);
  });

  it('does not capture with malformed domain settings even when the site was selected', async () => {
    configure = async () => ({...config, settings:{...settings, blockedDomains:42}});
    const status = monitorAiPage();
    await advance(2600);
    expect(status().state).toBe('error');
    expect(sent).toHaveLength(0);
  });

  it('offers all chunks before a slow receipt and saves new messages while still waiting', async () => {
    leaf().innerHTML = many;
    let release!: (result: object) => void;
    save = async batch => batch.turns[0].index === 0
      ? new Promise(resolve => {release = resolve;}) : {ok:true};
    const status = monitorAiPage();
    await advance(2000);
    expect(sent.map(b=>b.turns.length)).toEqual([24,24,2]);
    history.replaceState(null,'','/c/sample?view=latest');
    leaf().insertAdjacentHTML('beforeend', answer);
    await advance(63000);
    expect(sent.map(b=>b.turns.length)).toEqual([24,24,2,1]);
    expect(sent.at(-1)?.turns[0].text).toBe('Answer');
    release({ok:true,queued:true});
    await advance(10);
    expect(status().state).toBe('saved');
  });

  it('retries only an unacknowledged chunk after the worker disconnects', async () => {
    leaf().innerHTML = many;
    let fail = true;
    save = async batch => {
      if (fail && batch.turns[0].index === 24) {
        fail = false;
        throw Error('worker stopped');
      }
      return {ok:true};
    };
    const status = monitorAiPage();
    await advance(2000);
    expect(status().state).toBe('error');
    await advance(10000);
    expect(sent.map(b=>b.turns[0].index)).toEqual([0,24,48,24]);
    expect(status().state).toBe('saved');
  });

  it('retries only the hung chunk after 90 seconds and ignores its late receipt', async () => {
    leaf().innerHTML = many;
    let release!: (result: object) => void;
    save = async batch => batch.turns[0].index === 24
      ? new Promise(resolve => {release = resolve;}) : {ok:true};
    const status = monitorAiPage();
    await advance(91000);
    expect(sent.map(b=>b.turns[0].index)).toEqual([0,24,48]);
    save = async () => ({ok:true});
    await advance(8000);
    expect(sent.map(b=>b.turns[0].index)).toEqual([0,24,48,24]);
    release({ok:false});
    await advance(6000);
    expect(status().state).toBe('saved');
    expect(sent).toHaveLength(4);
  });

  it('retains only document-local paused digests and permits genuinely edited bodies', () => {
    const digests = new Set<string>();
    const previous = new StableTurns(digests);
    const original = {provider:'chatgpt',session:'sample',title:'',incomplete:false,
      turns:[{id:'ask',role:'user' as const,text:'Private fixture'}]};
    previous.observe(original,location.href,0);
    const [batch] = previous.observe(original,location.href,2000);
    previous.settle(batch,'paused',2200);
    expect([...digests]).toEqual([expect.stringMatching(/^[a-f0-9]{16}$/)]);
    const next = new StableTurns(digests);
    next.observe(original,location.href,3000);
    expect(next.observe(original,location.href,5000)).toEqual([]);
    original.turns[0].text = 'Updated';
    next.observe(original,location.href,6000);
    expect(next.observe(original,location.href,8000)[0].turns[0].text).toBe('Updated');
  });

  it('does not replay a paused prompt across settings changes, BFCache or SPA return', async () => {
    save = async () => ({ok:true,paused:true});
    const on = vi.spyOn(window,'addEventListener');
    monitorAiPage();
    const restore = on.mock.calls.find(([name])=>name==='pageshow')![1] as EventListener;
    on.mockRestore();
    await advance(2000);
    save = async () => ({ok:true});
    configure = async () => ({...config,settings:{...settings,browserLabel:'Another label'}});
    changed();
    await advance(3000);
    expect(sent).toHaveLength(1);
    restore(Object.assign(new Event('pageshow'),{persisted:true}));
    await advance(3000);
    expect(sent).toHaveLength(1);
    history.replaceState(null,'','/c/second');
    leaf().innerHTML = prompt('other');
    await advance(3000);
    history.replaceState(null,'','/c/sample');
    leaf().innerHTML = prompt('ask');
    await advance(3000);
    expect(sent.map(b=>b.session)).toEqual(['sample','second']);
  });

  it('does not resend a paused prompt on title change or stream completion', async () => {
    leaf().insertAdjacentHTML('beforeend', answer);
    const reply = leaf().lastElementChild!;
    reply.className = 'result-streaming';
    save = async () => ({ok:true,paused:true});
    const status = monitorAiPage();
    await advance(2100);
    expect(status().state).toBe('paused');
    save = async () => ({ok:true});
    document.title = 'New title';
    reply.className = '';
    await advance(3000);
    expect(sent.map(b => b.turns.map(t=>t.text))).toEqual([['Prompt ask'],['Answer']]);
  });

  it('detects a class-only end of streaming promptly without sending a draft', async () => {
    leaf().insertAdjacentHTML('beforeend', answer);
    const reply = leaf().lastElementChild!;
    reply.className = 'result-streaming';
    monitorAiPage();
    await advance(4200);
    expect(sent.flatMap(b=>b.turns.map(t=>t.text))).toEqual(['Prompt ask']);
    reply.className = '';
    await advance(3000);
    expect(sent.flatMap(b=>b.turns.filter(t=>t.role==='assistant').map(t=>t.text))).toEqual(['Answer']);
  });

  it('requires fresh settlement when an unstable row disappears and returns', async () => {
    leaf().insertAdjacentHTML('beforeend', answer);
    monitorAiPage();
    await advance(300);
    leaf().lastElementChild!.remove();
    await advance(2700);
    leaf().insertAdjacentHTML('beforeend', answer);
    await advance(900);
    leaf().lastElementChild!.textContent = 'Final';
    await advance(3200);
    expect(sent.flatMap(b=>b.turns.map(t=>t.text))).toEqual(['Prompt ask','Final']);
  });

  it('preserves status on query-only navigation during a delayed receipt', async () => {
    let release!: (result: object) => void;
    save = () => new Promise(resolve => {release = resolve;});
    const status = monitorAiPage();
    await advance(2100);
    history.replaceState(null,'','/c/sample?view=latest');
    release({ok:true,queued:true});
    await advance(3000);
    expect(status().state).toBe('queued');
    expect(sent).toHaveLength(1);
  });

  it('does not send retained rows under the next route after a failed handoff', async () => {
    leaf().insertAdjacentHTML('beforeend', answer);
    save = async () => ({ok:false});
    monitorAiPage();
    await advance(2000);
    save = async () => ({ok:true});
    history.replaceState(null, '', '/c/next');
    leaf().firstElementChild!.outerHTML = prompt('new');
    await advance(8000);
    expect(sent).toHaveLength(1);
    leaf().lastElementChild!.remove();
    await advance(3000);
    expect(sent[1].session).toBe('next');
    expect(sent[1].turns.map(t=>t.text)).toEqual(['Prompt new']);
  });

  it('permits the original route after a transient SPA switch without any DOM replacement', async () => {
    monitorAiPage();
    await advance(300);
    history.replaceState(null,'','/c/next');
    await advance(2500);
    expect(sent).toHaveLength(0);
    history.replaceState(null,'','/c/sample');
    await advance(3000);
    expect(sent.map(b=>b.session)).toEqual(['sample']);
  });

  it('drops retry work after revocation even when an earlier delivery fails late', async () => {
    let release!: (result: object) => void;
    save = () => new Promise(resolve => {release = resolve;});
    const status = monitorAiPage();
    await advance(2100);
    configure = async () => ({...config,settings:{...settings,aiSites:[]}});
    changed();
    release({ok:false});
    await advance(12000);
    expect(status().state).toBe('disabled');
    expect(sent).toHaveLength(1);
  });
});
