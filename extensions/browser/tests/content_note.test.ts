// @vitest-environment-options {"url":"https://board.example/stream?ref=tracking","pretendToBeVisual":true}
import { afterEach, beforeEach, expect, it } from 'vitest';
import { buildContentNote, noteAnchor } from '../src/content_note';
import { matchesSender } from '../src/background';
import type { FeedRecipe } from '../src/feed_recipe';
import { mayDeliver } from '../src/observations';
import { DEFAULT_SETTINGS } from '../src/types';

const profile: FeedRecipe = {
  schema: 1, name: 'sample', hosts: ['board.example'], routes: ['/stream'], exclude: ['private'],
  root: 'main', card: 'article', text: 'p', author: '.author', link: 'a.cover',
  permalink: '/posts/:id', controls: {},
};
const visit = 'a'.repeat(32);
const params = { visit, seq: 9, dwell: 20, depth: 0 };
const select = (el: Element) => {
  const range = document.createRange();
  range.selectNodeContents(el);
  window.getSelection()!.removeAllRanges();
  window.getSelection()!.addRange(range);
  return window.getSelection()!.toString();
};

beforeEach(() => {
  document.title = 'Field notes';
  document.body.innerHTML = '<main><article><a class="cover" href="/posts/7?ref=tracking">cover</a>' +
    '<span class="author">Writer</span><p>Selected idea</p><input value="PRIVATE">' +
    '<div hidden>PRIVATE</div><aside>Other story</aside><div data-private>PRIVATE</div>' +
    '</article></main>';
});
afterEach(() => {
  window.getSelection()!.removeAllRanges();
  document.body.replaceChildren();
});

it('keeps Note local, independent of reactions, and sanitized at the worker boundary', () => {
  const mark = buildContentNote(noteAnchor(document.body, visit), params)!;
  expect(mark).toMatchObject({
    kind: 'content_note', actor: 'self', privacy: { tier: 'shareable', device_bound: true, locked: true },
    context: { action: 'note', action_source: 'extension_command', note_target: 'page', content_source: 'dom' },
    provenance: { source_id: 'mv3:' + visit + '#note-9' },
  });
  expect(mark.content.text).toContain('Selected idea');
  expect(JSON.stringify(mark)).not.toMatch(/tracking|PRIVATE|Other story|reaction|item_visible_ms/);
  const tab = { id: 3, url: location.href } as chrome.tabs.Tab;
  expect(matchesSender(mark, { tab, url: location.href, frameId: 0 })).toBe(true);
  expect(matchesSender(mark, { tab, url: location.href, frameId: 1 })).toBe(false);
  expect(mayDeliver(mark, DEFAULT_SETTINGS)).toBe(true);
  expect(mayDeliver(mark, { ...DEFAULT_SETTINGS, blockedDomains: ['board.example'] })).toBe(false);
  expect(mayDeliver({ ...mark, privacy: { tier: 'shareable' } }, DEFAULT_SETTINGS)).toBe(false);
  expect(mayDeliver({ ...mark, privacy: { tier: 'shareable', locked: true } }, DEFAULT_SETTINGS)).toBe(false);
  expect(mayDeliver({ ...mark, privacy: { tier: 'shareable', device_bound: true } }, DEFAULT_SETTINGS)).toBe(false);
  expect(mayDeliver({ ...mark, privacy: { tier: 'local_only' } }, DEFAULT_SETTINGS)).toBe(true);
});

it('ignores automatic word selection after right click but never widens a stale explicit selection', () => {
  const text = document.querySelector('p')!;
  const before = noteAnchor(text, visit);
  const selectionText = select(text);
  expect(buildContentNote(before, { ...params, selectionText })?.context.note_target).toBe('page');
  const selected = noteAnchor(text, visit);
  expect(buildContentNote(selected, { ...params, selectionText })?.content.text).toBe('Selected idea');
  expect(buildContentNote(selected, params)).toBeUndefined();
  text.textContent = 'Changed';
  expect(buildContentNote(selected, { ...params, selectionText })).toBeUndefined();
});

it('attaches selected post text only to its permalink and does not fall back to the timeline', () => {
  const text = document.querySelector('p')!;
  const selectionText = select(text);
  const anchor = noteAnchor(text, visit, profile);
  const mark = buildContentNote(anchor, { ...params, selectionText }, profile)!;
  expect(mark.content).toMatchObject({ title: '', text: 'Selected idea', author: 'Writer' });
  expect(mark.context).toMatchObject({ note_target: 'selection', item_url: 'https://board.example/posts/7' });
  expect(mark.context.item_ref).toMatch(/^[0-9a-f]{16}$/);
  expect(noteAnchor(document.body, visit, profile)).toBeUndefined();
  document.querySelector('a')!.href = '/posts/8';
  expect(buildContentNote(anchor, { ...params, selectionText }, profile)).toBeUndefined();
});

it('rejects changed, detached, expired and private targets', () => {
  expect(noteAnchor(document.querySelector('input')!, visit)).toBeUndefined();
  expect(noteAnchor(document.querySelector('[data-private]')!, visit)).toBeUndefined();
  const p = document.querySelector('p')!;
  const anchor = noteAnchor(p, visit)!;
  expect(buildContentNote(anchor, { ...params, visit: 'b'.repeat(32) })).toBeUndefined();
  expect(buildContentNote({ ...anchor, opened: Date.now() - 61000 }, params)).toBeUndefined();
  p.remove();
  expect(buildContentNote(anchor, params)).toBeUndefined();
  expect(buildContentNote(undefined, params)).toBeUndefined();
});

it('bounds the retained text without tearing a surrogate pair or reading unrelated cards', () => {
  const p = document.querySelector('p')!;
  p.textContent = 'a'.repeat(4095) + '🌊';
  const selectionText = select(p);
  const mark = buildContentNote(noteAnchor(p, visit), { ...params, selectionText })!;
  expect(mark.context.truncated).toBe(true);
  expect(mark.content.text).toBe('a'.repeat(4095));
});
