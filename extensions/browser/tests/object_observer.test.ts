// @vitest-environment-options {"url":"https://observer.example/feed","pretendToBeVisual":true}
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ObjectObserver } from '../src/object_observer';
import { eligibleObjectUrl } from '../src/object_policy';
import { advance, MediaObserver } from '../src/object_media';
import { ObjectEvents } from '../src/object_events';
import { resolveObject } from '../src/object_semantics';
import { mayDeliver } from '../src/observations';
import { DEFAULT_SETTINGS, parseSettings, type BrowserRawEvent } from '../src/types';

const base = 'https://observer.example';
it.each(['http://observer.example/', 'https://inbox.example.org/a', base + '/messages/1',
  'https://192.168.3.4/a', 'https://app.local/', 'https://portal/', base + '/%61uth/1',
  base + '/p?access_token=redacted', base + '/p#/hello', base + '/stream.mp4', 'https://test@observer.example/',
  base + '/feed#inbox', base + '/feed?tab=messages', base + '/feed?view=private',
  base + '/feed?route=%2Fchat', base + '/chat', base + '/a?password=x', base + '/billing/invoice', base + '/p#!test', base + '/%zz',
])('rejects sensitive or indeterminate scope %s', raw => {
  expect(eligibleObjectUrl(raw)).toBe(false);
});
it('requires an explicit boolean opt-in even on upgrade', () => {
  expect(parseSettings({ trackFeed: true })?.trackObjects).toBe(false);
  expect(parseSettings({ trackObjects: 1 })).toBeNull();
  expect(eligibleObjectUrl(base + '/notes/201?utm_source=feed')).toBe(true);
});
it('separates rate-adjusted time and rejects jumps, stalls and suspension', () => {
  expect(advance(200, 400, 2)).toEqual({ wall: 200, played: 400 });
  expect(advance(200, 50, 0.5)).toEqual({ wall: 100, played: 50 });
  for (const [dt, jump, rate] of [[0, 1, 1], [200, 2000, 1], [2000, 2000, 1], [200, -100, 1],
    [200, 0, 1], [200, 100, NaN], [200, Infinity, 1], [100, 200, 0]]) expect(advance(dt, jump, rate)).toBeNull();
});

it('keeps contiguous media segments at the 30 second checkpoint without charging seeks', () => {
  vi.useFakeTimers();
  const trap = vi.spyOn(document, 'addEventListener');
  const emitted: BrowserRawEvent[] = [];
  const start = Date.now();
  let seq = 0;
  const session = { url: location.href, visit: '1'.repeat(32), seq: () => ++seq,
    dwell: () => Date.now() - start, active: () => true, emit: (event: BrowserRawEvent) => emitted.push(event) };
  const el = document.body.appendChild(document.createElement('video'));
  el.title = 'Spring';
  let paused = false;
  Object.defineProperty(el, 'paused', { get: () => paused });
  const media = new MediaObserver(session, new ObjectEvents(session), (target, now) =>
    ({ item: resolveObject(target)!, start: now, seq: session.seq(), sampled: now }));
  const dispatch = (type: string) => {
    const listener = trap.mock.calls.find(c => c[0] === type)![1] as EventListener;
    listener({ isTrusted: true, type, target: el } as unknown as Event);
  };
  try {
    dispatch('playing');
    for (let i = 1; i <= 31; i++) {
      vi.advanceTimersByTime(1000);
      el.currentTime = i;
      dispatch('timeupdate');
    }
    dispatch('seeking');
    el.currentTime = 90;
    dispatch('seeked');
    vi.advanceTimersByTime(500);
    el.currentTime = 90.5;
    paused = true;
    dispatch('pause');
    expect(emitted.map(e => e.context.playback_ms)).toEqual([30_000, 1000, 500]);
    expect(emitted.map(e => e.context.played_ms)).toEqual([30_000, 1000, 500]);
    expect(emitted[0].t_end).toBe(emitted[1].t_start);
  } finally {
    media.close(true);
    el.remove();
    trap.mockRestore();
    vi.useRealTimers();
  }
});

describe('foreground object lifecycle', () => {
  let observer: ObjectObserver;
  let emitted: BrowserRawEvent[];
  let roots: Set<Element>;
  let report: (el: Element, visible: boolean) => void;
  let article: Element;
  let control: Element;
  let active: boolean;
  const toggle = () => control.setAttribute('aria-pressed', 'true');
  const click = () => observer.intent(control, false, true);
  const tick = (ms: number) => vi.advanceTimersByTimeAsync(ms);
  const results = () => emitted.filter(e => e.kind === 'object_action').map(e => [e.context.reaction, e.context.reaction_evidence]);

  beforeEach(() => {
    vi.useFakeTimers();
    emitted = [];
    roots = new Set();
    active = true;
    const rect = { width: 300, height: 120 };
    vi.stubGlobal('IntersectionObserver', class {
      constructor(cb: (entries: object[]) => void) {
        report = (target, isIntersecting) => cb([{ target, isIntersecting, intersectionRect: rect,
          boundingClientRect: rect, rootBounds: rect }]);
      }
      observe(el: Element) { roots.add(el); }
      unobserve(el: Element) { roots.delete(el); }
      disconnect() { roots.clear(); }
    });
    document.body.innerHTML = '<article data-post-id="1"><h1>First</h1><button aria-pressed="false">Like</button></article>';
    article = document.querySelector('article')!;
    control = document.querySelector('button')!;
    const start = Date.now();
    let seq = 0;
    observer = new ObjectObserver({ url: location.href, visit: '1'.repeat(32), seq: () => ++seq,
      dwell: () => Date.now() - start, active: () => active, emit: ev => emitted.push(ev) });
  });

  afterEach(() => {
    observer.close(Date.now(), true);
    document.body.replaceChildren();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it('does not record a passing card, then splits reused nodes and keeps stable local IDs across checkpoints', async () => {
    report(article, true);
    await tick(730);
    report(article, false);
    expect(emitted).toEqual([]);
    report(article, true);
    await tick(31_000);
    observer.checkpoint(Date.now());
    expect(emitted[0].context.item_visible_ms).toBe(31_000);
    article.setAttribute('data-post-id', '2');
    article.querySelector('h1')!.textContent = 'Second';
    await tick(1400);
    observer.close(Date.now());
    expect(emitted.map(e => e.content.text)).toEqual(['First', 'Second']);
    expect(emitted[0].context.item_ref).not.toBe(emitted[1].context.item_ref);
    expect(emitted[1].context.item_visible_ms).toBeLessThanOrEqual(1400);
    expect(roots.size).toBe(0);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('waits for a late article to stabilize and never attributes placeholder dwell to it', async () => {
    article.removeAttribute('data-post-id');
    article.replaceChildren();
    report(article, true);
    await tick(1500);
    article.textContent = 'Arrived';
    await tick(950);
    observer.close(Date.now());
    expect(emitted[0].content.text).toBe('Arrived');
    expect(emitted[0].context.item_visible_ms).toBe(950);
  });

  it('discovers existing placeholders gaining a semantic role and releases disconnected roots', async () => {
    const row = document.body.appendChild(document.createElement('div'));
    row.textContent = 'Late comment';
    await tick(160);
    expect(roots.has(row)).toBe(false);
    row.setAttribute('role', 'comment');
    await tick(160);
    expect(roots.has(row)).toBe(true);
    report(row, true);
    await tick(850);
    row.remove();
    await tick(160);
    expect(roots.has(row)).toBe(false);
    expect(emitted[0].content.text).toBe('Late comment');
  });

  it('captures the content at the click even when a placeholder retained its stable ID', async () => {
    report(article, true);
    await tick(830);
    article.querySelector('h1')!.textContent = 'Final title';
    article.insertAdjacentHTML('beforeend', '<span rel=author>Fixture</span>' +
      '<time itemprop=datePublished datetime="2024-01-03T12:00Z"></time>');
    await tick(200);
    const target = click()!;
    toggle();
    await tick(1300);
    expect(emitted[0].content.title).toBe('First');
    const next = emitted[1];
    expect(next.provenance.source_id).toMatch('#object-' + target.seq);
    expect(next.content).toMatchObject({ title: 'Final title', author: 'Fixture', text: 'Final title' });
    expect(next.context.item_published_at_ms).toBe(Date.parse('2024-01-03T12:00Z'));
    expect(emitted[2].content).toMatchObject({ title: '', text: '' });
    expect(emitted[2].context.view_seq).toBe(target.seq);
    expect(emitted[2].context.item_published_at_ms).toBeUndefined();
  });

  it('waits out high-frequency row reuse without a style read per mutation', async () => {
    report(article, true);
    const styles = vi.spyOn(window, 'getComputedStyle');
    try {
      for (let i = 1; i <= 60; i++) {
        article.setAttribute('data-post-id', String(i));
        article.innerHTML = '<h2>News ' + i + '</h2><p>Body text</p><button>Like</button>';
        await tick(16);
      }
      expect(styles).not.toHaveBeenCalled();
      expect(emitted).toEqual([]);
      await tick(800);
      report(article, false);
      expect(emitted.map(r => r.content.title)).toEqual(['News 60']);
    } finally {
      styles.mockRestore();
    }
  });

  it('does not starve the initial sample when buttons update their counters', async () => {
    report(article, true);
    for (let i = 1; i <= 10; i++) {
      control.textContent = 'Like ' + i;
      await tick(100);
    }
    report(article, false);
    expect(emitted).toHaveLength(1);
    expect(emitted[0].context.item_visible_ms).toBe(1000);
    expect(emitted[0].content.text).toBe('First');
  });

  it('never treats an unstable state hidden for most of the observation window as confirmed', async () => {
    click();
    toggle();
    await tick(100);
    control.setAttribute('aria-hidden', 'true');
    await tick(900);
    control.removeAttribute('aria-hidden');
    await tick(300);
    expect(results()).toEqual([['like', 'unconfirmed']]);
  });

  it('retains zero-time evidence on a real action without granting page access on retry', async () => {
    const clicked = click()!;
    toggle();
    await tick(1400);
    const [view, action] = emitted;
    expect(view.context.item_visible_ms).toBe(0);
    expect(action.context.view_seq).toBe(clicked.seq);
    expect(action.context.item_ref).toBe(clicked.ref);
    expect(action.content.text).toBe('');
    expect(results()).toEqual([['like', 'ui_transition']]);
    for (const ev of emitted) {
      expect(ev.privacy).toEqual({ tier: 'shareable', device_bound: true, locked: true });
      const on = { ...DEFAULT_SETTINGS, trackObjects: true };
      expect(mayDeliver(ev, DEFAULT_SETTINGS)).toBe(false);
      expect(mayDeliver(ev, on)).toBe(true);
      expect(mayDeliver(ev, { ...on, blockedDomains: ['observer.example'] })).toBe(false);
    }
  });

  it('distinguishes a quick second click from a page rollback', async () => {
    click();
    toggle();
    await tick(50);
    click();
    control.setAttribute('aria-pressed', 'false');
    await tick(1500);
    expect(results()).toEqual([['like', 'ui_transition'], ['unlike', 'ui_transition']]);
    click();
    toggle();
    await tick(200);
    control.setAttribute('aria-pressed', 'false');
    await tick(1500);
    expect(results().at(-1)).toEqual(['like', 'rolled_back']);
  });

  it('never confirms a different item following a UI flip, missing label, or loss of focus', async () => {
    click();
    toggle();
    await tick(150);
    article.setAttribute('data-post-id', '2');
    await tick(1400);
    click();
    control.textContent = 'Unknown';
    await tick(1400);
    control.textContent = 'Like';
    click();
    active = false;
    observer.close(Date.now());
    expect(results().map(pair => pair[1])).toEqual(['unconfirmed', 'unconfirmed', 'unconfirmed']);
    expect(click()).toBeUndefined();
  });

  it('allows a unique re-rendered button but refuses two interchangeable replacements', async () => {
    click();
    control.outerHTML = '<button>Unlike</button>';
    await tick(1400);
    control = article.querySelector('button')!;
    click();
    control.outerHTML = '<button>Like</button><button>Like</button>';
    await tick(1400);
    expect(results()).toEqual([['like', 'ui_transition'], ['unlike', 'unconfirmed']]);
  });

  it('keeps measuring the new card when a click races the batched identity check', async () => {
    report(article, true);
    await tick(850);
    article.setAttribute('data-post-id', '2');
    article.querySelector('h1')!.textContent = 'Next';
    await tick(30);
    const action = click()!;
    toggle();
    await tick(1700);
    observer.close(Date.now());
    const next = emitted.filter(e => e.kind === 'object_view' && e.context.item_ref === action.ref);
    expect(next).toHaveLength(2);
    expect(next[0].provenance.source_id).toBe(next[1].provenance.source_id);
    expect(next[1].context.item_visible_ms).toBe(1700);
  });

  it('rotates late mounted rows into the bounded observation set without following every scroll', async () => {
    article.insertAdjacentHTML('afterend', '<article>More</article>'.repeat(410));
    const hit = vi.fn(() => document.body.lastElementChild);
    const descriptor = Object.getOwnPropertyDescriptor(document, 'elementFromPoint');
    Object.defineProperty(document, 'elementFromPoint', { configurable: true, value: hit });
    try {
      await tick(150);
      for (let i = 0; i < 20; i++) document.dispatchEvent(new Event('scroll'));
      await tick(260);
      expect(hit.mock.calls.length).toBeLessThanOrEqual(15);
      expect(roots.size).toBeLessThanOrEqual(384);
      expect(roots.has(document.body.lastElementChild!)).toBe(true);
    } finally {
      if (descriptor) Object.defineProperty(document, 'elementFromPoint', descriptor);
      else Reflect.deleteProperty(document, 'elementFromPoint');
    }
  });

  it('drops sensitive containers and cancels pending effects on discard', async () => {
    article.insertAdjacentHTML('beforeend', '<input type=password>');
    expect(click()).toBeUndefined();
    article.querySelector('input')!.remove();
    click();
    observer.close(Date.now(), true);
    toggle();
    await tick(5000);
    expect(results()).toEqual([]);
    expect(vi.getTimerCount()).toBe(0);
  });
});
