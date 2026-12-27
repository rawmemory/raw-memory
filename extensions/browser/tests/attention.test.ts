// @vitest-environment-options {"url":"https://stream.example/home","pretendToBeVisual":true}
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { estimateArticle } from '../src/extractor';
import { FeedObserver, inView, isFeedSelection, readItem } from '../src/feed';
import { feedAllowed, feedSite, type FeedRecipe } from '../src/feed_recipe';
import { NavigationLeads } from '../src/navigation';
import { mayDeliver, registerDocument, validateObservations } from '../src/observations';
import { pageRef } from '../src/page_evidence';
import { ReadingProgress, readingLength } from '../src/reading';
import { EffectiveDwellTracker } from '../src/dwell';
import { DEFAULT_SETTINGS, parseSettings, type BrowserRawEvent } from '../src/types';

const profile: FeedRecipe = {
  schema: 1, name: 'fixture', hosts: ['stream.example'],
  routes: ['/home', '/:user', '/:user/posts/:id'], exclude: ['private', 'account'],
  root: 'main', card: 'article', text: 'section', author: '[role=heading]',
  permalink: '/:user/posts/:id', controls: { like: ['[data-testid=on]', '[data-testid=off]'] },
};
const url = location.href, visit = '1'.repeat(32), other = '2'.repeat(32);
const cardBody = (id: number) => '<div role=heading><a>Author</a></div>' +
  '<a href="/fixture/posts/' + id + '?token=PRIVATE"><time datetime="2026-01-01">time</time></a>' +
  '<section>海风 Post ' + id + '<form>PRIVATE</form><span hidden>PRIVATE</span>' +
  '<span contenteditable>PRIVATE</span><button>PRIVATE</button>' +
  '<article><section>PRIVATE</section></article></section><button data-testid=on>action</button>';

it('defaults apply only to valid settings and preserve older pauses and exclusions', () => {
  expect(parseSettings(undefined)).toMatchObject({ trackReading: true, trackFeed: true, trackLinks: true,
    sidebarEnabled: false, recordActivity: false });
  expect(parseSettings({ enabled: false, blockedDomains: ['private.example'] })).toMatchObject({
    enabled: false, blockedDomains: ['private.example'],
  });
  for (const bad of [null, 'bad', [], { trackFeed: 'false' }, { blockedDomains: 0 }, { recordActivity: 1 }]) {
    expect(parseSettings(bad)).toBeNull();
  }
});

describe('article measurements', () => {
  it('counts separate units without hyperlink destinations or punctuation', () => {
    expect(readingLength('[测试](https://link.example/extra-word) Hello, e-mail 2026! 𠮷')).toEqual({
      han_chars: 3, latin_words: 3,
    });
    expect(readingLength(']('.repeat(50000) + 'hello').latin_words).toBe(1);
  });

  it('samples a short visit without retaining text, editable nodes or an entire timeline', () => {
    document.body.innerHTML = '<article>大海 Bird <span hidden>PRIVATE</span>' +
      '<form><input value="PRIVATE">EDIT</form><button>press</button><i contenteditable>REDACT</i>' +
      '<section>蓝天 cloud</section></article>';
    const estimate = estimateArticle(document);
    expect(estimate).toMatchObject({ han_chars: 4, latin_words: 2, truncated: false });
    expect(JSON.stringify(estimate)).not.toContain('Bird');
    document.querySelector('article')!.textContent = '水'.repeat(70_000);
    expect(estimateArticle(document)).toMatchObject({ han_chars: 64000, truncated: true });
    document.body.appendChild(document.createElement('article'));
    expect(estimateArticle(document)).toBeUndefined();
    document.body.replaceChildren();
  });

  it('does not charge the part jumped over or split duplicate progress revisions', () => {
    const tracker = new EffectiveDwellTracker({}, 0);
    const progress = new ReadingProgress();
    progress.resume(0);
    progress.sample(650, 200, 2000, 0);
    progress.moved(900);
    progress.sample(1150, 200, 2000, 800);
    progress.sample(1750, 200, 2000, 1800);
    let seq = 0;
    const at = (ms: number) => progress.observe({
      tracker, url, visit, at: ms, reason: 'hidden', nextSeq: () => ++seq, scrollable: true,
    });
    expect(at(999)).toBeNull();
    expect(at(1800)?.context.viewport_coverage).toBe(.2);
    expect(at(1800)).toBeNull();
    expect(at(1700)).toBeNull();
    progress.sample(3100, 200, 4000, 0);
    expect(at(3200)?.context.viewport_coverage).toBe(.05);
    expect(seq).toBe(2);
  });

  it('accepts a top document on exit despite Chromium frame renumbering, never another document', async () => {
    const data: Record<string, unknown> = {};
    const session = {
      get: vi.fn(async () => data),
      set: vi.fn(async obj => Object.assign(data, obj)),
    };
    vi.stubGlobal('chrome', { storage: { session, local: session } });
    try {
      const initial = { frameId: 0, tab: { id: 62, windowId: 4, url }, url, documentId: 'original' };
      await registerDocument(visit, pageRef(url), initial as chrome.runtime.MessageSender, DEFAULT_SETTINGS);
      const ev = new ReadingProgress().observe({ tracker: new EffectiveDwellTracker({}, 0), url, visit,
        at: 1400, reason: 'pagehide', nextSeq: () => 1, scrollable: true })!;
      const exiting = { ...initial, tab: { ...initial.tab, url: 'https://other.example/' },
        documentLifecycle: 'pending_deletion', frameId: 8 };
      const check = (change: object) => validateObservations([ev],
        { ...exiting, ...change } as chrome.runtime.MessageSender, DEFAULT_SETTINGS, () => false);
      expect(await check({})).toBe(true);
      expect(await check({ documentId: 'different' })).toBe(false);
      expect(await check({ documentLifecycle: 'active' })).toBe(false);
      expect(await check({ tab: { ...initial.tab, incognito: true } })).toBe(false);
      expect(await check({ tab: { ...initial.tab, id: 300 } })).toBe(false);
      expect(mayDeliver(ev, { ...DEFAULT_SETTINGS, trackReading: false })).toBe(false);
      expect(ev.privacy).toEqual({ tier: 'shareable', device_bound: true, locked: true });
      expect(mayDeliver(ev, { ...DEFAULT_SETTINGS, blockedDomains: ['stream.example'] })).toBe(false);
      ev.context.visit_id = other;
      expect(await check({})).toBe(false);
    } finally { vi.unstubAllGlobals(); }
  });
});

describe('scoped feed observation', () => {
  let io: IntersectionObserverCallback;
  let done: FeedObserver;
  let data: BrowserRawEvent[];
  let card: Element;
  let active: boolean;
  let seq: number;
  const toggle = (el: Element, yes = true) => io([{
    target: el, isIntersecting: yes, boundingClientRect: { width: 300, height: 180 },
    intersectionRect: { width: 300, height: yes ? 120 : 0 },
  } as IntersectionObserverEntry], {} as IntersectionObserver);
  beforeEach(() => {
    vi.useFakeTimers();
    vi.stubGlobal('IntersectionObserver', class {
      constructor(cb: IntersectionObserverCallback) { io = cb; }
      observe() {} unobserve() {} disconnect() {}
    });
    document.body.innerHTML = '<main><article>' + cardBody(7) + '</article></main>';
    card = document.querySelector('article')!;
    active = true;
    seq = 0;
    data = [];
    const start = Date.now();
    done = new FeedObserver(profile, {
      url, visit, seq: () => ++seq, dwell: () => Date.now() - start, active: () => active, emit: e => data.push(e),
    });
  });
  afterEach(() => {
    done.close();
    vi.useRealTimers();
    vi.unstubAllGlobals();
    document.body.replaceChildren();
  });

  it('only allows supported routes on a scoped host', () => {
    expect(feedSite(url, [profile])).toBe(profile);
    expect(feedAllowed(url, profile)).toBe(true);
    for (const path of ['/account', '/private', '/PRIVATE', '/private/thread', '/id/posts/wrong', '/home#/private']) {
      expect(feedAllowed(location.origin + path, profile)).toBe(false);
    }
    expect(feedAllowed('https://stream.example.invalid/home', profile)).toBe(false);
    expect(feedAllowed('http://stream.example/home', profile)).toBe(false);
  });

  it('rejects slivers but permits large posts occupying half a screen', () => {
    const entry = (width: number, height: number) => inView({
      boundingClientRect: { width: 400, height: 2400 },
      rootBounds: { width: 400, height: 900 }, intersectionRect: { width, height }, isIntersecting: true,
    } as IntersectionObserverEntry);
    expect(entry(390, 450)).toBe(true);
    expect(entry(180, 460)).toBe(false);
    expect(entry(400, 449)).toBe(false);
  });

  it('ignores a covered feed and reads the visible detail byline, excluding comments', () => {
    const rule = { ...profile, card: 'article,.detail', detailCard: '.detail' };
    const detail = document.createElement('div');
    detail.className = 'detail';
    detail.innerHTML = '<div role=heading hidden>Hidden</div>' +
      '<div role=comment><div role=heading>Commenter</div></div>' +
      '<div role=heading><a>Actual author</a></div><section>Detail</section>';
    card.after(detail);
    try {
      history.replaceState(null, '', '/fixture/posts/9');
      expect(readItem(card, rule)).toBeNull();
      expect(readItem(detail, rule)).toMatchObject({
        author: 'Actual author', text: 'Detail', url: location.origin + '/fixture/posts/9',
      });
      detail.after(detail.cloneNode(true));
      expect(readItem(detail, rule)).toBeNull();
    } finally { history.replaceState(null, '', url); }
    expect(readItem(card, rule)?.author).toBe('Author');
  });

  it('reads only the visible card text and a query-free identity', () => {
    expect(readItem(card, profile)).toMatchObject({ text: '海风 Post 7', author: 'Author',
      url: 'https://stream.example/fixture/posts/7', truncated: false });
    card.querySelector('section')!.textContent = 'a'.repeat(9000);
    expect(readItem(card, profile)?.truncated).toBe(true);
    expect(readItem(card, profile)?.text).toHaveLength(4096);
    card.querySelector('time')!.parentElement!.setAttribute('href', 'https://wrong.example/id/posts/7');
    expect(readItem(card, profile)).toBeNull();
    card.innerHTML = cardBody(7);
    card.parentElement!.setAttribute('role', 'dialog');
    expect(readItem(card, profile)).toBeNull();
  });

  it('never treats a private drawer or a multi-card selection as an excerpt', () => {
    const selection = window.getSelection()!;
    const range = document.createRange();
    range.selectNodeContents(card.querySelector('section')!.firstChild!);
    selection.removeAllRanges();
    selection.addRange(range);
    expect(isFeedSelection(selection, profile)).toBe(true);
    const drawer = document.createElement('section');
    drawer.textContent = 'private drawer';
    document.body.appendChild(drawer);
    range.setEndAfter(drawer);
    expect(isFeedSelection(selection, profile)).toBe(false);
    range.selectNodeContents(drawer);
    expect(isFeedSelection(selection, profile)).toBe(false);
    selection.removeAllRanges();
  });

  it('drops fleeting items, keeps hydrated cards and separates recycled identities', async () => {
    toggle(card);
    await vi.advanceTimersByTimeAsync(749);
    toggle(card, false);
    expect(data).toHaveLength(0);
    card.innerHTML = '';
    toggle(card);
    await vi.advanceTimersByTimeAsync(300);
    card.innerHTML = cardBody(10);
    await vi.advanceTimersByTimeAsync(1020);
    card.innerHTML = cardBody(11);
    await vi.advanceTimersByTimeAsync(0);
    toggle(card);
    await vi.advanceTimersByTimeAsync(1200);
    toggle(card, false);
    expect(data.map(e => [e.content.text, e.context.item_visible_ms])).toEqual([
      ['海风 Post 10', 1020], ['海风 Post 11', 1200],
    ]);
    expect(JSON.stringify(data)).not.toContain('PRIVATE');
    for (const item of data) expect(item.privacy).toEqual({ tier: 'shareable', device_bound: true, locked: true });
  });

  it('keeps one stable exposure across a checkpoint and closes on a hidden ancestor', async () => {
    toggle(card);
    await vi.advanceTimersByTimeAsync(60_100);
    done.checkpoint(Date.now());
    await vi.advanceTimersByTimeAsync(2500);
    card.parentElement!.setAttribute('aria-hidden', 'true');
    await vi.advanceTimersByTimeAsync(1500);
    done.close();
    expect(data.map(e => e.context.item_visible_ms)).toEqual([60100, 62600]);
    expect(data[1].provenance.source_id).toBe(data[0].provenance.source_id);
    expect(data[1].context.capture_seq).toBeGreaterThan(data[0].context.capture_seq!);
  });

  it('a fast pass never walks the text or reads computed styles', async () => {
    const style = vi.spyOn(window, 'getComputedStyle');
    toggle(card);
    await vi.advanceTimersByTimeAsync(250);
    toggle(card, false);
    expect(style).not.toHaveBeenCalled();
    style.mockRestore();
    expect(vi.getTimerCount()).toBe(0);
  });


  it('preserves an early click without crediting a different recycled card', async () => {
    toggle(card);
    await vi.advanceTimersByTimeAsync(72);
    done.intent(card.querySelector('[data-testid]')!, true);
    expect(data[0].context.item_visible_ms).toBe(72);
    card.innerHTML = cardBody(8);
    card.querySelector('[data-testid]')!.setAttribute('data-testid', 'off');
    await vi.advanceTimersByTimeAsync(1200);
    expect(data.map(e => e.kind)).toEqual(['feed_view', 'feed_reaction']);
    expect(data[1].privacy).toEqual({ tier: 'shareable', device_bound: true, locked: true });
    expect(data[1].context.reaction_evidence).toBe('unconfirmed');
    expect(data[1].context.item_url).toBe(data[0].context.item_url);
    expect(data[0].content.text).toContain('Post 7');
  });

  it('publishes before the user leaves, extending the same interval on departure', async () => {
    toggle(card);
    await vi.advanceTimersByTimeAsync(1500);
    done.checkpoint(Date.now());
    expect(data.map(e => e.context.item_visible_ms)).toEqual([1500]);
    await vi.advanceTimersByTimeAsync(1500);
    done.checkpoint(Date.now());
    expect(data).toHaveLength(1);
    done.close();
    expect(data[1].provenance.source_id).toEqual(data[0].provenance.source_id);
    expect(data[1].context.item_visible_ms).toBe(3000);
  });

  it('requires an owned visible save entry and never confirms a disappearing menu', async () => {
    done.close();
    done = new FeedObserver({ ...profile, semantic: ['save', 'upvote'] }, {
      url, visit, seq: () => ++seq, dwell: () => 0, active: () => active, emit: e => data.push(e),
    });
    const host = document.createElement('div');
    card.append(host);
    const shadow = host.attachShadow({ mode: 'open' });
    shadow.innerHTML = '<button aria-haspopup="menu">Open</button><div role="menuitem">Save</div>';
    const entry = shadow.lastElementChild!;
    const detached = entry.cloneNode(true) as Element;
    document.body.append(detached);
    done.intent(detached, true);
    done.intent(shadow.firstElementChild!, true);
    done.intent(entry, false);
    entry.textContent = 'Upvote';
    done.intent(entry, true);
    entry.textContent = 'Save';
    expect(data).toHaveLength(0);
    done.intent(entry, true);
    entry.remove();
    await vi.advanceTimersByTimeAsync(5100);
    expect(data.map(e => e.kind)).toEqual(['feed_view', 'feed_reaction']);
    expect(data[1].context).toMatchObject({
      reaction: 'save', reaction_evidence: 'unconfirmed', item_ref: data[0].context.item_ref,
    });
  });

  it('drops pending actions and timers when permission is withdrawn', async () => {
    toggle(card);
    done.intent(card.querySelector('[data-testid]')!, true);
    done.close(Date.now(), true);
    await vi.advanceTimersByTimeAsync(6000);
    expect(data.map(e => e.kind)).toEqual(['feed_view']);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('accepts a unique owned bookmark link and rejects ambiguous, nested or hidden candidates', () => {
    const a = card.querySelector('a[href]')!;
    a.remove();
    card.insertAdjacentHTML('afterbegin', '<a rel=bookmark href="/sample/posts/7">Open</a>');
    expect(readItem(card, profile)?.url).toBe(location.origin + '/sample/posts/7');
    card.insertAdjacentHTML('afterbegin', '<a rel=bookmark href="/sample/posts/8">Open</a>');
    expect(readItem(card, profile)).toBeNull();
    card.querySelector('a')!.remove();
    card.setAttribute('data-sensitive', '');
    expect(readItem(card, profile)).toBeNull();
    expect(done.intent(card.querySelector('[data-testid]')!, true)).toBeUndefined();
  });

  it('rejects unexpected controls, duplicate controls and nested comments', async () => {
    const button = card.querySelector('[data-testid]')!;
    button.insertAdjacentHTML('afterend', '<button data-testid=off>Other action</button>');
    done.intent(button, true);
    await vi.advanceTimersByTimeAsync(6000);
    expect(data).toHaveLength(0);
    button.nextElementSibling!.remove();
    button.setAttribute('role', 'comment');
    expect(done.intent(button, true)).toBeUndefined();
    expect(data).toHaveLength(0);
  });

  it('caps live roots and rotates in a deep card on overflow', async () => {
    done.close();
    const watched = new Set<Element>();
    vi.stubGlobal('IntersectionObserver', class {
      constructor(cb: IntersectionObserverCallback) { io = cb; }
      observe(el: Element) { watched.add(el); }
      unobserve(el: Element) { watched.delete(el); }
      disconnect() { watched.clear(); }
    });
    const main = document.querySelector('main')!;
    main.innerHTML = '<article></article>'.repeat(1500);
    const last = main.lastElementChild!;
    last.innerHTML = cardBody(54);
    const hit = vi.fn(() => last);
    const original = Object.getOwnPropertyDescriptor(document, 'elementFromPoint');
    Object.defineProperty(document, 'elementFromPoint', { configurable: true, value: hit });
    try {
      done = new FeedObserver(profile, {
        url, visit, seq: () => ++seq, dwell: () => 1500, active: () => active, emit: e => data.push(e),
      });
      expect(watched.size).toBe(384);
      expect(watched.has(last)).toBe(false);
      await vi.advanceTimersByTimeAsync(230);
      expect(watched.has(last)).toBe(true);
      expect(watched.size).toBe(384);
      toggle(last);
      await vi.advanceTimersByTimeAsync(1000);
      done.close();
      expect(data[0].content.text).toBe('海风 Post 54');
      expect(watched.size).toBe(0);
      expect(hit.mock.calls.length).toBeLessThanOrEqual(20);
      document.dispatchEvent(new Event('scroll'));
      expect(vi.getTimerCount()).toBe(0);
    } finally {
      if (original) Object.defineProperty(document, 'elementFromPoint', original);
      else Reflect.deleteProperty(document, 'elementFromPoint');
    }
  });

  it('never attaches a stale action to an unrelated post or to a private overlay', async () => {
    toggle(card);
    await vi.advanceTimersByTimeAsync(500);
    const button = card.querySelector('[data-testid]')!;
    done.intent(button, true);
    card.setAttribute('data-private', '');
    button.setAttribute('data-testid', 'off');
    await vi.advanceTimersByTimeAsync(5500);
    expect(data.find(e => e.kind === 'feed_reaction')?.context.reaction_evidence).toBe('unconfirmed');
    expect(done.intent(button, true)).toBeUndefined();
  });

  it('observes a control at the edge of a card without inventing dwell', async () => {
    const button = card.querySelector('[data-testid]')!;
    done.intent(button, true);
    button.setAttribute('data-testid', 'off');
    await vi.advanceTimersByTimeAsync(850);
    done.close();
    expect(data.map(e => e.kind)).toEqual(['feed_view', 'feed_reaction']);
    expect(data[0].context.item_visible_ms).toBe(0);
    expect(data[0].content.text).toBe('海风 Post 7');
    expect(data[1].context.reaction_evidence).toBe('ui_transition');
    expect(data[0].provenance.source_id).toBe('mv3:' + visit + '#view-' + data[1].context.view_seq);
  });

  it('requires a trusted gesture and inverse state with no rollback', async () => {
    toggle(card);
    const button = card.querySelector('[data-testid]')!;
    const set = (value: string) => button.setAttribute('data-testid', value);
    const actions = () => data.filter(e => e.kind === 'feed_reaction');
    done.intent(button, false);
    set('off');
    await vi.advanceTimersByTimeAsync(800);
    set('on');
    done.intent(button, true);
    await vi.advanceTimersByTimeAsync(5100);
    done.intent(button, true);
    set('off');
    await vi.advanceTimersByTimeAsync(250);
    set('on');
    await vi.advanceTimersByTimeAsync(850);
    expect(actions().map(e => e.context.reaction_evidence)).toEqual(['unconfirmed', 'rolled_back']);
    done.intent(button, true);
    set('off');
    await vi.advanceTimersByTimeAsync(100);
    done.intent(button, true);
    set('on');
    await vi.advanceTimersByTimeAsync(700);
    expect(actions().filter(e => e.context.reaction_evidence === 'ui_transition')
      .map(e => e.context.reaction)).toEqual(['like', 'unlike']);
    done.intent(button, true);
    set('off');
    await vi.advanceTimersByTimeAsync(10);
    active = false;
    done.close();
    await vi.advanceTimersByTimeAsync(800);
    expect(actions()).toHaveLength(5);
    expect(actions()[4].context.reaction_evidence).toBe('unconfirmed');
    expect(vi.getTimerCount()).toBe(0);
  });
});

it('binds just one recent unambiguous gesture to its target or opener', () => {
  const leads = new NavigationLeads();
  const dest = 'https://story.example/read?part=2';
  const tab = { id: 5, incognito: false };
  const lead = { url, at: 1000, visit, tab: 5, page: pageRef(url), target: pageRef(dest) };
  const take = (id: number, at: number, openerTabId?: number) =>
    leads.take({ ...tab, id, openerTabId }, other, dest, [], at);
  leads.add(lead);
  expect(take(8, 2100)).toBeUndefined();
  const followed = take(8, 2300, tab.id);
  expect(followed?.context.navigation_source).toBe('opener_tab');
  expect(followed?.content.url).toBe('https://story.example/read');
  expect(mayDeliver(followed!, { ...DEFAULT_SETTINGS, trackLinks: false })).toBe(false);
  expect(followed!.privacy).toEqual({ tier: 'shareable', device_bound: true, locked: true });
  expect(take(8, 2350, tab.id)).toBeUndefined();
  leads.add(lead);
  leads.add(lead);
  expect(take(5, 2400)).toBeUndefined();
  leads.add(lead);
  expect(take(5, 13001)).toBeUndefined();
  leads.add({ ...lead, target: 'x', expanded: pageRef(dest), item: '123' });
  expect(take(5, 2400)?.context).toMatchObject({ target_match: 'expanded', from_item: '123', navigation_source: 'same_tab' });
  leads.add(lead);
  expect(leads.take(tab, other, dest, ['stream.example'], 3000)).toBeUndefined();
});
