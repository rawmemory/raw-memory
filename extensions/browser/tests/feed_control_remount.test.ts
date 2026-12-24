// @vitest-environment-options {"url":"https://stream.example/home","pretendToBeVisual":true}
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { FeedObserver } from '../src/feed';
import { feedControl } from '../src/feed_controls';
import type { FeedRecipe } from '../src/feed_recipe';
import type { BrowserRawEvent } from '../src/types';

const rule: FeedRecipe = {
  schema: 1, name: 'fixture', hosts: ['stream.example'], routes: ['/home'], exclude: [],
  root: 'main', card: 'article', text: 'section', author: '.by', permalink: '/posts/:id',
  controls: { repost: ['[data-testid=share]', '[data-testid=shared]'] },
  icons: { like: ['.heart', ['empty', 'outline'], 'filled'], save: ['.pin', 'pin', 'pinned'] },
  semantic: ['upvote', 'save'],
};
const icon = (cls: string, state: string) =>
  `<span class="${cls}"><svg aria-hidden="true"><use xlink:href="/icons/sprite.6.7.svg#${state}"></use></svg></span>`;
const visit = 'a'.repeat(32);
let feed: FeedObserver, card: Element, bar: Element;
let data: BrowserRawEvent[];
const actions = () => data.filter(e => e.kind === 'feed_reaction');

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal('IntersectionObserver', class { observe() {} unobserve() {} disconnect() {} });
  document.body.innerHTML = `<main><article><a rel="bookmark" href="/posts/7">Open</a>
    <section>Public post</section>
    <div class="comment-item">${icon('heart', 'filled')}</div>
    <div class="comment-item">${icon('heart', 'empty')}</div>
    <div class="bar">${icon('heart', 'outline')}${icon('pin', 'pin')}</div>
    </article></main>`;
  card = document.querySelector('article')!;
  bar = card.querySelector('.bar')!;
  data = [];
  let seq = 0;
  feed = new FeedObserver(rule, {
    url: location.href, visit, seq: () => ++seq, dwell: () => 0,
    active: () => true, emit: e => data.push(e),
  });
});

afterEach(() => {
  feed.close(Date.now(), true);
  vi.unstubAllGlobals();
  vi.useRealTimers();
  document.body.replaceChildren();
});

it('keeps the clicked public item and its view through a wrapper replacement and undo', async () => {
  for (const comment of card.querySelectorAll('.comment-item .heart')) {
    expect(feed.intent(comment, true)).toBeUndefined();
  }
  const heart = () => bar.querySelector('.heart')!;
  feed.intent(heart(), false);
  expect(data).toHaveLength(0);
  feed.intent(heart(), true);
  heart().outerHTML = icon('heart', 'filled');
  await vi.advanceTimersByTimeAsync(90);
  feed.intent(heart(), true);
  heart().outerHTML = icon('heart', 'empty');
  await vi.advanceTimersByTimeAsync(750);
  expect(actions().map(e => [e.context.reaction, e.context.reaction_evidence])).toEqual([
    ['like', 'ui_transition'], ['unlike', 'ui_transition'],
  ]);
  for (const e of actions()) {
    expect(e.context.item_url).toBe(location.origin + '/posts/7');
    expect(e.context.item_ref).toBe(data[0].context.item_ref);
    expect(data[0].provenance.source_id).toBe('mv3:' + visit + '#view-' + e.context.view_seq);
  }
  expect(JSON.stringify(data)).not.toContain('/icons/');
  expect(vi.getTimerCount()).toBe(0);
});

it('records a reverted save and never confirms a failed or missing button', async () => {
  const pin = () => bar.querySelector('.pin')!;
  feed.intent(pin(), true);
  pin().outerHTML = icon('pin', 'pinned');
  await vi.advanceTimersByTimeAsync(150);
  pin().outerHTML = icon('pin', 'pin');
  await vi.advanceTimersByTimeAsync(5200);
  feed.intent(pin(), true);
  await vi.advanceTimersByTimeAsync(5200);
  feed.intent(pin(), true);
  pin().remove();
  await vi.advanceTimersByTimeAsync(5200);
  expect(actions().map(e => e.context.reaction_evidence)).toEqual(['rolled_back', 'unconfirmed', 'unconfirmed']);
});

it('does not mistake a private, nested or differently positioned icon for a public state', () => {
  const heart = bar.querySelector('.heart')!;
  const clicked = feedControl(heart, card, rule)!;
  expect(clicked.read()).toBe(false);
  for (const wrapper of ['<div data-private>', '<div class="comment-item">', '<article>']) {
    heart.innerHTML = wrapper + '<svg><use href="#filled"></use></svg>';
    expect(clicked.read()).toBeNull();
  }
  heart.outerHTML = '<span></span>' + icon('heart', 'filled');
  expect(clicked.read()).toBeNull();
});

it('checks a re-rendered button in its own open shadow tree without borrowing another menu', async () => {
  const shadow = bar.attachShadow({ mode: 'open' });
  shadow.innerHTML = '<button aria-label="Upvote" aria-pressed="false"></button><div role="menuitem">Save</div>';
  const button = shadow.firstElementChild!;
  feed.intent(button, true);
  button.outerHTML = '<button aria-label="Upvote" aria-pressed="true"></button>';
  await vi.advanceTimersByTimeAsync(720);
  const entry = shadow.lastElementChild!;
  feed.intent(entry, true);
  entry.outerHTML = '<div role="menuitem">Unsave</div>';
  await vi.advanceTimersByTimeAsync(5100);
  expect(actions().map(e => e.context.reaction_evidence)).toEqual(['ui_transition', 'unconfirmed']);
});

it('restores the remaining observation window after a transient gap in the controls', async () => {
  bar.innerHTML = '<button data-testid="share"></button>';
  feed.intent(bar.firstElementChild!, true);
  bar.innerHTML = '<button data-testid="shared"></button>';
  await vi.advanceTimersByTimeAsync(120);
  bar.replaceChildren();
  await vi.advanceTimersByTimeAsync(950);
  expect(actions()).toHaveLength(0);
  bar.innerHTML = '<button data-testid="shared"></button>';
  await vi.advanceTimersByTimeAsync(750);
  expect(actions()[0].context.reaction_evidence).toBe('ui_transition');
  expect(vi.getTimerCount()).toBe(0);
});

it('notices an asynchronous namespaced update on the replacement within the same toolbar', async () => {
  const pin = () => bar.querySelector('.pin')!;
  feed.intent(pin(), true);
  // Chromium omits namespaced SVG mutations for attributeFilter. JSDOM
  // does not, so independently assert the unfiltered observer's local scope.
  expect(feedControl(pin(), card, rule)?.watch).toBe(bar);
  pin().outerHTML = icon('pin', 'pin');
  await vi.advanceTimersByTimeAsync(120);
  pin().querySelector('use')!.setAttributeNS('http://www.w3.org/1999/xlink', 'xlink:href', '#pinned');
  await vi.advanceTimersByTimeAsync(720);
  expect(actions()[0]?.context).toMatchObject({ reaction: 'save', reaction_evidence: 'ui_transition' });
  expect(vi.getTimerCount()).toBe(0);
});
