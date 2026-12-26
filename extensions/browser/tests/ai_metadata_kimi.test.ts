// @vitest-environment jsdom
// @vitest-environment-options {"url":"https://www.kimi.com/chat/fixture"}
import { afterEach, describe, expect, it, vi } from 'vitest';
import { targets } from '../src/ai_metadata_dom';
import { kimiTimes } from '../src/ai_metadata_kimi';
import '../src/ai_metadata_main';
import { readAiPage } from '../src/ai_sites';

const session = 'fixture', first = 1_700_000_000_123, second = first + 8000;
const expected = [[0, first], [1, second]];

function fixture() {
  const prompt = 'u'.repeat(20), answer = 'a'.repeat(20);
  document.body.innerHTML = '<main data-v-app>' +
    '<div class="chat-content-item chat-content-item-user" data-archer-id="' + prompt + '">Question</div>' +
    '<div class="chat-content-item chat-content-item-assistant" data-archer-id="' + answer + '">Answer</div>' +
    '</main>';
  const root = document.querySelector('main')!;
  const rows = targets(document, 'm');
  const segments = rows.map(({id}, slot) => ({
    id, parentId: slot ? prompt : session, role: slot ? 3 : 2, isStreaming: false,
    createTime: {seconds: slot ? 1_700_000_008n : 1_700_000_000n, nanos: 123_999_999},
  }));
  const hosts = rows.map(({el}, slot) => ({el, children: [{props: {segment: segments[slot]}}]}));
  const wrappers = hosts.map(subTree => ({el: subTree.el, component: {subTree}, children: {}}));
  const tree = {children: [...wrappers] as unknown[]};
  Object.assign(root, {_vnode: {component: {subTree: tree}}});
  return {read: () => kimiTimes(rows, session), rows, root, segments, hosts, wrappers, tree};
}

afterEach(() => {
  vi.restoreAllMocks();
  document.body.replaceChildren();
});

describe('Kimi creation times from mounted Vue rows', () => {
  it('sends only slots and milliseconds across worlds and reports DOM disagreements', () => {
    const {rows} = fixture();
    const spy = vi.spyOn(window, 'dispatchEvent');
    expect(readAiPage(document, document.URL)?.turns).toMatchObject([
      {role: 'user', at: first, time_source: 'rendered'},
      {role: 'assistant', at: second, time_source: 'rendered'},
    ]);
    const details = spy.mock.calls.map(([event]) => (event as CustomEvent).detail);
    expect(details).toHaveLength(2);
    expect(JSON.parse(details[1])).toEqual(expected);
    rows[1].el.setAttribute('data-create-time', String(second + 1001));
    const reply = readAiPage(document, document.URL, 'history-window')?.turns[1];
    expect(reply?.time_conflict).toBe(true);
    expect(reply?.at).toBeUndefined();
    expect(reply?.time_source).toBeUndefined();
    document.body.insertAdjacentHTML('afterbegin',
      '<aside class="next-sidebar-history-item is-active">' +
      '<a class="next-sidebar-history-item__link" href="/chat/other">Other</a></aside>');
    expect(readAiPage(document, document.URL)).toBeNull();
  });

  it('returns only ordered slots and milliseconds, ignoring component wrappers and unrelated props', () => {
    const {read, segments, wrappers} = fixture();
    const trap = vi.fn();
    Object.defineProperty(segments[0], 'text', {get: trap});
    Object.defineProperty(wrappers[0].children, 'default', {get: trap});
    Object.assign(wrappers[0], {props: {segment: segments[1]}});
    expect(read()).toEqual(expected);
    expect(trap).not.toHaveBeenCalled();
  });

  it.each([
    {id: 'wrong'}, {role: 2}, {role: '3'}, {parentId: session}, {parentId: 'another'},
  ])('rejects an inconsistent segment %j', change => {
    const {read, segments} = fixture();
    Object.assign(segments[1], change);
    expect(read()).toEqual([]);
  });

  it('requires an unbroken parent chain rooted in this session and matching live elements', () => {
    const {rows, read, segments} = fixture();
    expect(kimiTimes(rows, 'another')).toEqual([]);
    expect(kimiTimes(rows.slice(1), session)).toEqual([]);
    expect(kimiTimes([rows[0], rows[0]], session)).toEqual([]);
    segments[0].parentId = 'another';
    expect(read()).toEqual([]);
    segments[0].parentId = session;
    rows[1].el.setAttribute('data-archer-id', 'changed');
    expect(read()).toEqual([]);
    rows[1].el.remove();
    expect(read()).toEqual([]);
  });

  it('ignores late, incomplete or malformed creation times without borrowing adjacent times', () => {
    const {read, segments} = fixture();
    const segment = segments[1];
    segment.isStreaming = true;
    expect(read()).toEqual([[0, first]]);
    segment.isStreaming = false;
    for (const stamp of [null, {seconds: 1_700_000_008, nanos: 0}, {seconds: 0n, nanos: 0},
      {seconds: 99_999_999_999n, nanos: 0}, {seconds: 1_700_000_008n, nanos: -1},
      {seconds: 1_700_000_008n, nanos: 0.1}, {seconds: 1_700_000_008n, nanos: 1_000_000_000}]) {
      Object.assign(segment, {createTime: stamp});
      expect(read()).toEqual([[0, first]]);
    }
  });

  it('rejects reversed timestamps, duplicate matches, out-of-order or absent rows', () => {
    const {read, tree, segments, wrappers, hosts} = fixture();
    segments[1].createTime.seconds -= 9n;
    expect(read()).toEqual([]);
    segments[1].createTime.seconds += 9n;
    tree.children.reverse();
    expect(read()).toEqual([]);
    tree.children = [...wrappers, {...hosts[0]}];
    expect(read()).toEqual([]);
    tree.children = wrappers.slice(0, 1);
    expect(read()).toEqual([]);
    tree.children = wrappers;
    hosts[1].children.push(hosts[1].children[0]);
    expect(read()).toEqual([]);
    Object.assign(hosts[1], {children: [{children: [{props: {segment: segments[1]}}]}]});
    expect(read()).toEqual([]);
  });

  it('visits a shared vnode only once when projected through a component slot', () => {
    const {read, wrappers, hosts, tree} = fixture();
    wrappers[0].children = [hosts[0]];
    tree.children.push({children: [...wrappers, ...hosts]});
    expect(read()).toEqual(expected);
  });

  it('never invokes accessors, including on optional flags and array indices', () => {
    const trap = vi.fn();
    for (const key of ['_vnode', '0', 'isStreaming', 'seconds']) {
      const {read, root, segments, tree} = fixture();
      const owner = key === '_vnode' ? root : key === '0' ? tree.children :
        key === 'isStreaming' ? segments[0] : segments[0].createTime;
      Object.defineProperty(owner, key, {get: trap});
      expect(read()).toEqual([]);
    }
    expect(trap).not.toHaveBeenCalled();
  });

  it('bounds cycles, depth and sparse array lengths even after matching all visible rows', () => {
    const {read, tree} = fixture();
    tree.children.push(tree);
    expect(read()).toEqual([]);
    let deep: unknown = {};
    for (let i = 0; i < 400; i++) deep = {component: {subTree: deep}};
    tree.children[2] = deep;
    expect(read()).toEqual([]);
    tree.children[2] = {children: new Array(100_001)};
    expect(read()).toEqual([]);
  });
});
