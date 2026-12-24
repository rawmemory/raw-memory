// @vitest-environment-options {"url":"https://notes.example/explore","pretendToBeVisual":true}
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { FeedObserver, readItem } from '../src/feed';
import type { FeedRecipe } from '../src/feed_recipe';
import type { BrowserRawEvent } from '../src/types';

const profile: FeedRecipe = {
  schema: 1, name: 'sample', hosts: ['notes.example'], routes: ['/explore', '/explore/:id'],
  exclude: ['private'], root: 'main', card: 'section.card,.detail', detailCard: '.detail',
  text: '.headline,.description', author: '.byline', link: 'a.open', permalink: '/explore/:id',
  controls: { like: ['[data-testid=like]', '[data-testid=undo]'] },
};
const markup = '<a class="open" href="/explore/17?token=PRIVATE">Open</a>' +
  '<div class="headline">A sample</div><button data-testid="like">Like</button>';

describe('feed visibility during rendering and navigation', () => {
  let io: IntersectionObserverCallback;
  let observer: FeedObserver;
  let watched: Set<Element>;
  let data: BrowserRawEvent[];
  let main: Element;
  let reobserve: ReturnType<typeof vi.fn>;

  function open(rule = profile) {
    const page = location.href, start = Date.now();
    let seq = 0;
    observer = new FeedObserver(rule, {
      url: page, visit: 'a'.repeat(32), seq: () => ++seq, dwell: () => Date.now() - start,
      active: () => location.href === page, emit: e => data.push(e),
    });
  }
  function show(el: Element, width = 300, height = 180, visible = height) {
    expect(watched.has(el)).toBe(true);
    io([{
      target: el, isIntersecting: visible > 0,
      boundingClientRect: { width, height }, rootBounds: { width: 1000, height: 750 },
      intersectionRect: { width, height: visible },
    } as IntersectionObserverEntry], {} as IntersectionObserver);
  }
  beforeEach(() => {
    vi.useFakeTimers();
    watched = new Set();
    reobserve = vi.fn((target: Element) => watched.add(target));
    vi.stubGlobal('IntersectionObserverEntry', class {});
    vi.stubGlobal('IntersectionObserver', class {
      constructor(cb: IntersectionObserverCallback) { io = cb; }
      observe = reobserve;
      unobserve(target: Element) { watched.delete(target); }
      disconnect() { watched.clear(); }
    });
    data = [];
    document.body.innerHTML = '<main></main>';
    main = document.querySelector('main')!;
  });
  afterEach(() => {
    observer?.close();
    history.replaceState(null, '', '/explore');
    document.body.replaceChildren();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it('discovers late class hydration and selects the visible owned text and byline', async () => {
    main.innerHTML = '<section><div class="headline" hidden>PRIVATE</div>' +
      '<div class="byline" hidden>PRIVATE</div>' +
      '<div role="comment"><div class="headline">PRIVATE</div><div class="byline">PRIVATE</div></div>' +
      markup + '<div class="byline">Sample author</div></section>';
    const card = main.firstElementChild!;
    open();
    expect(watched.size).toBe(0);
    card.classList.add('card');
    await vi.advanceTimersByTimeAsync(0);
    show(card);
    await vi.advanceTimersByTimeAsync(1000);
    observer.close();
    expect(data).toHaveLength(1);
    expect(data[0].content).toMatchObject({ text: 'A sample', author: 'Sample author' });
    expect(JSON.stringify(data)).not.toContain('PRIVATE');
  });

  it('allows one rendered detail with a hidden stale sibling, never two visible details or a covered list', async () => {
    main.innerHTML = '<section class="card">' + markup + '</section>' +
      '<div class="detail" style="display:none"><div class="description">PRIVATE</div></div>' +
      '<div class="detail"><div class="description">Visible description</div></div>';
    history.replaceState(null, '', '/explore/23?token=PRIVATE');
    open();
    const card = main.firstElementChild!, detail = main.lastElementChild!, stale = detail.previousElementSibling!;
    expect(watched.has(card)).toBe(false);
    expect(readItem(stale, profile)).toBeNull();
    expect(readItem(card, profile)).toBeNull();
    expect(readItem(detail, profile)?.text).toBe('Visible description');
    stale.removeAttribute('style');
    expect(readItem(detail, profile)).toBeNull();
    show(detail);
    await vi.advanceTimersByTimeAsync(800);
    stale.remove();
    await vi.advanceTimersByTimeAsync(1000);
    observer.close();
    expect(data).toHaveLength(1);
    expect(data[0].context).toMatchObject({ item_url: location.origin + '/explore/23', item_visible_ms: 1000 });
    expect(data[0].content.text).toBe('Visible description');
    expect(JSON.stringify(data)).not.toContain('PRIVATE');
  });

  it('updates an existing snapshot when description text arrives late without reusing the previous item', async () => {
    main.innerHTML = '<section class="card">' + markup + '<div class="description"> </div></section>';
    const card = main.firstElementChild!;
    open();
    show(card);
    await vi.advanceTimersByTimeAsync(1550);
    observer.checkpoint(Date.now());
    expect(data[0].content.text).toBe('A sample');
    card.querySelector('.description')!.firstChild!.nodeValue = 'More details';
    await vi.advanceTimersByTimeAsync(1500);
    observer.checkpoint(Date.now());
    expect(data.at(-1)?.content.text).toBe('A sample More details');
    expect(data.at(-1)?.provenance.source_id).toBe(data[0].provenance.source_id);
    card.querySelector('a')!.href = '/explore/24';
    card.querySelector('.description')!.textContent = 'New body';
    await vi.advanceTimersByTimeAsync(100);
    expect(JSON.stringify(data)).not.toContain('New body');
  });

  it('binds a reused detail only after its route and parent ID agree', async () => {
    const rule = { ...profile, detailIdAttribute: 'data-item-id' };
    history.replaceState(null, '', '/explore/24');
    main.innerHTML = '<div data-item-id="17"><div class="detail"><div class="headline">Old</div></div></div>';
    const card = main.querySelector('.detail')!;
    open(rule);
    show(card);
    await vi.advanceTimersByTimeAsync(900);
    expect(readItem(card, rule)).toBeNull();
    card.querySelector('.headline')!.textContent = 'Current';
    card.parentElement!.setAttribute('data-item-id', '24');
    await vi.advanceTimersByTimeAsync(700);
    card.insertAdjacentHTML('beforeend', '<div class="description">Later<span class="chat">PRIVATE</span>' +
      '<span data-comment-id="1">PRIVATE</span></div>');
    await vi.advanceTimersByTimeAsync(300);
    history.replaceState(null, '', '/explore/25');
    observer.close();
    expect(data).toHaveLength(1);
    expect(data[0].context).toMatchObject({ item_url: location.origin + '/explore/24', item_visible_ms: 1000 });
    expect(data[0].content.text).toBe('Current Later');
    expect(readItem(card, rule)).toBeNull();
    expect(vi.getTimerCount()).toBe(0);
  });

  it('ignores changing counter labels while still observing a description revealed by class', async () => {
    history.replaceState(null, '', '/explore/24');
    main.innerHTML = '<style>.concealed{display:none}</style><div class="detail">' +
      '<div class="headline">Title</div><div class="description concealed">Visible later</div>' +
      '<span class="counter">0</span></div>';
    const card = main.lastElementChild!, counter = card.querySelector('.counter')!;
    open();
    show(card);
    await vi.advanceTimersByTimeAsync(900);
    const query = vi.spyOn(card, 'querySelectorAll');
    for (let i = 0; i < 40; i++) {
      counter.firstChild!.nodeValue = String(i);
      counter.classList.toggle('active');
      await Promise.resolve();
    }
    await vi.advanceTimersByTimeAsync(350);
    expect(query).not.toHaveBeenCalled();
    expect(vi.getTimerCount()).toBe(0);
    card.querySelector('.description')!.classList.remove('concealed');
    await vi.advanceTimersByTimeAsync(250);
    observer.close();
    expect(data.map(e => e.content.text)).toEqual(['Title Visible later']);
  });

  it('rechecks oversized cards at scroll end even if their area ratio never reaches the next IO threshold', async () => {
    main.innerHTML = '<section class="card">' + markup + '</section>';
    const card = main.firstElementChild!;
    open();
    show(card, 600, 20000, 180);
    await vi.advanceTimersByTimeAsync(1800);
    expect(data).toHaveLength(0);
    document.dispatchEvent(new Event('scrollend'));
    expect(reobserve).toHaveBeenCalledTimes(2);
    show(card, 600, 20000, 600);
    await vi.advanceTimersByTimeAsync(900);
    observer.close();
    document.dispatchEvent(new Event('scrollend'));
    expect(reobserve).toHaveBeenCalledTimes(2);
    expect(data.map(e => e.context.item_visible_ms)).toEqual([900]);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('does not count a card behind a full-screen modal, and resumes after it leaves', async () => {
    main.innerHTML = '<section class="card">' + markup + '</section><dialog open></dialog>';
    const card = main.firstElementChild!, dialog = main.lastElementChild!;
    const prior = Object.getOwnPropertyDescriptor(document, 'elementFromPoint');
    const hit = vi.fn(() => dialog.isConnected ? dialog : card);
    Object.defineProperty(document, 'elementFromPoint', { configurable: true, value: hit });
    vi.spyOn(card, 'getBoundingClientRect').mockReturnValue(new DOMRect(20, 20, 300, 180));
    try {
      open();
      show(card);
      await vi.advanceTimersByTimeAsync(1800);
      observer.checkpoint(Date.now());
      expect(data).toHaveLength(0);
      dialog.remove();
      await vi.advanceTimersByTimeAsync(50);
      observer.checkpoint(Date.now());
      await vi.advanceTimersByTimeAsync(850);
      observer.close();
      expect(data).toHaveLength(1);
      expect(data[0].context.item_visible_ms).toBeLessThanOrEqual(900);
      expect(hit).toHaveBeenCalled();
    } finally {
      if (prior) Object.defineProperty(document, 'elementFromPoint', prior);
      else Reflect.deleteProperty(document, 'elementFromPoint');
    }
  });
});
