// @vitest-environment jsdom
// @vitest-environment-options {"url":"https://chatgpt.com/"}
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  MAX_METADATA_DETAIL_CHARS,
  messageTimes,
  sidebarRevisions,
} from '../src/ai_metadata';
import { META_EVENT } from '../src/ai_metadata_dom';
import '../src/ai_metadata_main';
import { readAiPage } from '../src/ai_sites';
import { discoverHistory } from '../src/ai_history_list';

const time = Date.UTC(2025,4,2);
const assistant = time + 8100;
const el = (selector: string) => document.querySelector(selector)!;
type Fiber = {
  tag?: number;
  stateNode?: unknown;
  return?: Fiber;
  alternate?: Fiber;
  sibling?: Fiber;
  child?: Fiber;
  memoizedProps?: unknown;
  memoizedState?: unknown;
  updateQueue?: unknown;
};

function attach(element: Element, props: unknown) {
  const root: Fiber = {tag:3};
  root.stateNode = {current:root};
  const owner: Fiber = {return:root, memoizedProps:props};
  const host: Fiber = {return:owner, stateNode:element};
  root.child = owner;
  owner.child = host;
  Object.assign(element,{'__reactFiber$fixture':host});
  return {host,owner,root};
}

function conversation() {
  history.replaceState({},'', '/c/fixture');
  document.body.innerHTML = '<main><div data-turn-key="turn">' +
    '<div data-chatgpt-search-unit-key="turn:user" data-chatgpt-search-message-ids="prompt">' +
    '<div data-accepted-prompt-id="prompt"><div data-user-message-bubble="true">Text</div></div></div>' +
    '<div data-chatgpt-search-unit-key="turn:assistant" data-chatgpt-search-message-ids="reply reply">' +
    '<div data-chatgpt-assistant-response data-final-response><div data-response-body="reply">Text</div></div></div>' +
    '</div></main>';
  const entry = {id:'turn',conversationId:'fixture',turn:{items:[
    {type:'user-message',messageId:'prompt'},
    {type:'assistant-message',messageId:'reply',phase:'final_answer'},
  ]}};
  const node = (id: string, role: string, date: number, parent?: string) => ({
    id, parent, message:{id,author:{role},create_time:date/1000,content:'private fixture'},
  });
  const mapping = {
    prompt:node('prompt','user',time),
    reply:node('reply','assistant',assistant,'prompt'),
    variant:node('variant','assistant',time + 12000,'prompt'),
  };
  const data = {mapping,current_node:'reply'};
  const view = {renderedConversation:data,renderedTurns:[entry]};
  const tree = attach(el('[data-turn-key]'),{conversationId:'fixture'});
  tree.host.memoizedProps = {entry};
  tree.owner.memoizedState = {memoizedState:[view]};
  return {...tree,view,data,entry};
}

function list(path = '/') {
  history.replaceState({},'',path);
  const shell = path === '/' ? 'nav' : 'main';
  document.body.innerHTML = '<'+shell+'><a href="/c/fixture">Test</a></'+shell+'>';
  return attach(el('a'),{conversation:{id:'fixture',update_time:new Date(time).toISOString()}});
}

beforeEach(()=>history.replaceState({},'', '/'));
afterEach(()=>{
  document.body.replaceChildren();
  vi.restoreAllMocks();
});

describe('rendered message time evidence',()=>{
  it('matches both exact IDs and roles and never passes plaintext or IDs across worlds',()=>{
    conversation();
    const spy = vi.spyOn(window,'dispatchEvent');
    expect([...messageTimes(document)]).toEqual([['user:prompt',time],['assistant:reply',assistant]]);
    const result = spy.mock.calls.map(([e])=>(e as CustomEvent).detail);
    expect(result).toHaveLength(2);
    expect(JSON.parse(result[1])).toEqual([[0,time],[1,assistant]]);
    expect(JSON.stringify(result)).not.toMatch(/private fixture|prompt|fixture|reply|Text/);
  });

  it('preserves time through the ordinary and historical readers, never fills a missing node',()=>{
    const {data} = conversation();
    expect(readAiPage(document,location.href)?.turns).toMatchObject([
      {role:'user',id:'prompt',at:time},{role:'assistant',id:'reply',at:assistant},
    ]);
    data.current_node='variant';
    const page = readAiPage(document,location.href,'history-window');
    expect(page?.turns.map(t=>t.at)).toEqual([time,undefined]);
    expect(page?.turns.map(t=>t.text)).toEqual(['Text','Text']);
  });

  it('accepts the committed memo cache even when the DOM points at an old render',()=>{
    const {owner,root,view,host} = conversation();
    const newRoot: Fiber = {tag:3,stateNode:root.stateNode,alternate:root};
    root.stateNode = newRoot.stateNode = {current:newRoot};
    root.alternate = newRoot;
    const newOwner: Fiber = {return:newRoot,alternate:owner,memoizedProps:owner.memoizedProps,
      updateQueue:{memoCache:{data:[[view]]}}};
    owner.alternate = newOwner;
    const newHost: Fiber = {return:newOwner,alternate:host,stateNode:host.stateNode,memoizedProps:host.memoizedProps};
    host.alternate = newHost;
    newRoot.child = newOwner;
    newOwner.child = newHost;
    owner.memoizedState = {memoizedState:{...view,renderedConversation:{mapping:{}}}};
    expect(messageTimes(document).get('assistant:reply')).toBe(assistant);
    newRoot.child = undefined;
    expect(messageTimes(document).size).toBe(0);
  });

  it('reads a late committed entry in a 254-row cache and bounds adversarial rows',()=>{
    const {owner,view} = conversation();
    owner.memoizedState = null;
    const rows: unknown[][] = Array.from({length:254},()=>Array(10).fill(null));
    rows[253][9] = view;
    owner.updateQueue = {memoCache:{data:rows}};
    expect([...messageTimes(document)]).toEqual([['user:prompt',time],['assistant:reply',assistant]]);
    rows[0] = new Array(5001);
    expect(messageTimes(document).size).toBe(0);
    rows.length = 513;
    expect(messageTimes(document).size).toBe(0);
  });

  it('cannot recycle an old turn after a route change, render or branch edit',()=>{
    const {data,view,entry} = conversation();
    history.replaceState({},'', '/c/unrelated');
    expect(messageTimes(document).size).toBe(0);
    history.replaceState({},'', '/c/fixture');
    data.current_node = 'variant';
    expect([...messageTimes(document)]).toEqual([['user:prompt',time]]);
    view.renderedTurns = [{...entry,turn:{...entry.turn}}];
    expect(messageTimes(document).size).toBe(0);
  });

  it('never relabels a non-final assistant message or a conflicting semantic ID',()=>{
    const {entry} = conversation();
    entry.turn.items[1].phase = 'analysis';
    expect([...messageTimes(document)]).toEqual([['user:prompt',time]]);
    el('[data-chatgpt-search-unit-key="turn:user"]').setAttribute('data-chatgpt-search-message-ids','other');
    expect(messageTimes(document).size).toBe(0);
  });

  it('drops role, timestamp, mapping ID and path mismatches',()=>{
    const {mapping} = conversation().data;
    mapping.prompt.message.author.role = 'assistant';
    mapping.reply.message.id = 'variant';
    expect(messageTimes(document).size).toBe(0);
    mapping.prompt.message.author.role = 'user';
    mapping.reply.message.id = 'reply';
    mapping.prompt.message.create_time = Date.now()/1000+500;
    mapping.reply.message.create_time = Number.NaN;
    expect(messageTimes(document).size).toBe(0);
    mapping.prompt.message.create_time = time/1000;
    mapping.prompt.parent = 'reply';
    expect(messageTimes(document).size).toBe(0);
  });

  it('does not run property getters and rejects ambiguous snapshots',()=>{
    const {owner,view,data} = conversation();
    const getter = vi.fn(()=>time);
    Object.defineProperty(data.mapping.prompt.message,'create_time',{get:getter});
    expect([...messageTimes(document)]).toEqual([['assistant:reply',assistant]]);
    expect(getter).not.toHaveBeenCalled();
    owner.updateQueue={memoCache:{data:[[{...view,renderedConversation:{...data,current_node:'variant'}}]]}};
    expect(messageTimes(document).size).toBe(0);
  });

  it('ignores hidden, temporary, shared and unattached conversations',()=>{
    conversation();
    el('main').setAttribute('hidden','');
    expect(messageTimes(document).size).toBe(0);
    el('main').removeAttribute('hidden');
    el('main').setAttribute('data-temporary-chat','true');
    expect(messageTimes(document).size).toBe(0);
    el('main').removeAttribute('data-temporary-chat');
    history.replaceState({},'', '/share/fixture');
    expect(messageTimes(document).size).toBe(0);
    expect(messageTimes(document.implementation.createHTMLDocument()).size).toBe(0);
  });
});

describe('conversation revisions',()=>{
  it.each(['/','/g/g-demo/project','/settings/archived-chats'])('looks up only the rendered link at %s',path=>{
    const {owner} = list(path);
    expect(sidebarRevisions(document).get('fixture')).toBe(time);
    owner.memoizedProps = {item:{conversation_id:'fixture',update_time:time/1000}};
    expect(sidebarRevisions(document).get('fixture')).toBe(time);
    owner.memoizedProps = {item:{conversation_id:'other',update_time:time/1000}};
    expect(sidebarRevisions(document).size).toBe(0);
  });

  it('accepts an archive update only for the rendered archive row',()=>{
    const {owner}=list('/settings/archived-chats');
    owner.memoizedProps={archivedTask:{id:'fixture',update_time:new Date(time).toISOString()}};
    expect(sidebarRevisions(document).get('fixture')).toBe(time);
    owner.memoizedProps={archivedTask:{id:'unknown',update_time:new Date(time).toISOString()}};
    expect(sidebarRevisions(document).size).toBe(0);
  });

  it('rejects unmounted, cross-origin and conflicting link evidence',()=>{
    const {owner} = list();
    const anchor = el('a');
    anchor.setAttribute('href','https://example.org/c/fixture');
    expect(sidebarRevisions(document).size).toBe(0);
    anchor.setAttribute('href','/c/fixture');
    owner.memoizedProps = {item:{id:'fixture',update_time:time},conversation:{id:'fixture',update_time:assistant}};
    expect(sidebarRevisions(document).size).toBe(0);
    owner.memoizedProps = {id:'fixture',update_time:time};
    const duplicate = anchor.cloneNode(true) as Element;
    el('nav').appendChild(duplicate);
    attach(duplicate,{id:'fixture',update_time:assistant});
    expect(sidebarRevisions(document).size).toBe(0);
    duplicate.remove();
    anchor.remove();
    expect(sidebarRevisions(document).size).toBe(0);
  });

  it('passes a uniquely matched update to the list scanner',async()=>{
    list();
    el('nav').setAttribute('data-app-action-sidebar-scroll','');
    const result = await discoverHistory(document,async()=>true,async()=>{},async()=>{});
    expect(result.items).toMatchObject([{path:'/c/fixture',revision:time}]);
  });

  it('rejects in-flight slot replacement',()=>{
    list();
    const key = '00000000-0000-0000-0000-000000000000' as const;
    vi.spyOn(window.crypto,'randomUUID').mockReturnValue(key);
    window.addEventListener(META_EVENT+':s'+key,()=>el('a').setAttribute('href','/c/replaced'),
      {capture:true,once:true});
    expect(sidebarRevisions(document).size).toBe(0);
  });

  it('drops conflicting replies even if a page knows the request id',()=>{
    list();
    const key = '00000000-0000-0000-0000-000000000000' as const;
    vi.spyOn(window.crypto,'randomUUID').mockReturnValue(key);
    const marker = META_EVENT+':s'+key;
    window.addEventListener(marker,()=>{
      window.dispatchEvent(new CustomEvent(marker,{detail:JSON.stringify([[0,assistant]])}));
    },{capture:true,once:true});
    expect(sidebarRevisions(document).size).toBe(0);
  });
});

describe('untrusted CustomEvent.detail size and shape hardening', () => {
  function withForgedReply(makeReply: (marker: string) => Event) {
    const origDispatch = window.dispatchEvent.bind(window);
    return vi.spyOn(window, 'dispatchEvent').mockImplementation(ev => {
      if (ev.type === META_EVENT) {
        const key = String((ev as CustomEvent).detail);
        return origDispatch(makeReply(META_EVENT + ':' + key));
      }
      return origDispatch(ev);
    });
  }

  it('rejects oversized CustomEvent.detail strings before calling JSON.parse', () => {
    conversation();
    const parseSpy = vi.spyOn(JSON, 'parse');

    // Exceeds per-row cap (2 * 32 + 2 = 66 chars)
    const spy1 = withForgedReply(marker =>
      new CustomEvent(marker, { detail: '[' + ' '.repeat(128) + '[0,' + time + ']]' }));
    expect(messageTimes(document).size).toBe(0);
    expect(parseSpy).not.toHaveBeenCalled();
    spy1.mockRestore();

    // Exceeds global hard ceiling (MAX_METADATA_DETAIL_CHARS)
    const huge = '[' + ' '.repeat(MAX_METADATA_DETAIL_CHARS + 64) + ']';
    const spy2 = withForgedReply(marker => new CustomEvent(marker, { detail: huge }));
    expect(messageTimes(document).size).toBe(0);
    expect(parseSpy).not.toHaveBeenCalled();
    spy2.mockRestore();

    // Sanity: a well-formed bounded forged reply IS parsed and accepted
    const spy3 = withForgedReply(marker =>
      new CustomEvent(marker, { detail: JSON.stringify([[0, time], [1, assistant]]) }));
    expect([...messageTimes(document)]).toEqual([['user:prompt', time], ['assistant:reply', assistant]]);
    expect(parseSpy).toHaveBeenCalledTimes(1);
    spy3.mockRestore();
  });

  it('rejects non-string, malformed, non-array, throwing-getter, and excess-entry replies without throwing', () => {
    conversation();
    const parseSpy = vi.spyOn(JSON, 'parse');

    for (const bad of [null, undefined, 42, { 0: time }, [[0, time]], '', '{}', '"str"', 'null']) {
      const spy = withForgedReply(marker => new CustomEvent(marker, { detail: bad }));
      expect(messageTimes(document).size).toBe(0);
      spy.mockRestore();
    }
    expect(parseSpy).not.toHaveBeenCalled();

    // Throwing detail getter must never escape or break the observer
    const throwSpy = withForgedReply(marker => {
      const ev = new CustomEvent(marker);
      Object.defineProperty(ev, 'detail', {
        get() { throw new Error('hostile getter'); },
      });
      return ev;
    });
    expect(messageTimes(document).size).toBe(0);
    throwSpy.mockRestore();

    // Malformed bracketed JSON & excess entry counts (> rows.length = 2)
    for (const badJson of ['[not-json]', '[]', '[[0,' + time + '],[1,' + assistant + '],[2,' + assistant + ']]']) {
      const spy = withForgedReply(marker => new CustomEvent(marker, { detail: badJson }));
      expect(messageTimes(document).size).toBe(0);
      spy.mockRestore();
    }
  });
});
