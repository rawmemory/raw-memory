import { describe, expect, it } from 'vitest';

import { EventSpool } from '../src/spool';
import type { BrowserRawEvent, Reaction } from '../src/types';

function queue(limit: number, bytes?: number) {
  const stored = new Map<string, unknown>();
  return new EventSpool({
    async get(key) { return structuredClone(stored.get(key)); },
    async set(key, value) { stored.set(key, structuredClone(value)); },
  }, limit, bytes);
}

function view(seq: number, generic = false): BrowserRawEvent {
  const visit = 'a'.repeat(32);
  const url = 'https://stream.example.org/home';
  return {
    source: 'browser', actor: 'self', kind: generic ? 'object_view' : 'feed_view', t_start: 10, t_end: 20,
    content: { url, url_norm: url, title: '', text: '观察到的正文' },
    context: {
      dwell_ms: 10, scroll_depth: 0, word_count: 6, curation_tier: 'raw', capture_seq: seq + 1,
      profile_ref: 'b'.repeat(16), page_ref: 'c'.repeat(16), visit_id: visit, item_ref: String(seq).padStart(16, '0'),
      item_url: 'https://stream.example.org/post/' + seq,
      ...(generic ? { item_type: 'post', object_source: 'permalink' } as const : {}),
    },
    provenance: { connector: 'browser-mv3', locator: url, source_id: 'mv3:' + visit + (generic ? '#object-' : '#view-') + seq },
    privacy: { tier: 'local_only' },
  };
}

function action(item: BrowserRawEvent, n: number, reaction: Reaction = 'like'): BrowserRawEvent {
  const generic = item.kind === 'object_view';
  const result = structuredClone(item);
  result.kind = generic ? 'object_action' : 'feed_reaction';
  result.content.text = '';
  result.context.reaction = reaction;
  result.context.reaction_evidence = 'ui_transition';
  result.context.capture_seq = n;
  result.context.view_seq = Number(item.provenance.source_id.split('-').at(-1));
  result.provenance.source_id = 'mv3:' + item.context.visit_id + (generic ? '#interaction-' : '#reaction-') + n;
  return result;
}

describe.each([false, true])('offline view retention (generic=%s)', generic => {
  it('keeps a like and save bound to the same original view ahead of passive exposures', async () => {
    const spool = queue(3);
    const item = view(1, generic);
    const like = action(item, 3);
    const save = action(item, 4, 'save');
    await spool.enqueueMany([item, like, save]);
    await spool.enqueueMany([view(5, generic), view(6, generic)]);
    expect(await spool.list()).toEqual([item, like, save]);
    expect(await spool.lost()).toBe(2);
  });

  it('finds a later arriving view and keeps the newest revision under a byte cap', async () => {
    const item = view(1, generic);
    const like = action(item, 3);
    const updated = structuredClone(item);
    updated.context.capture_seq = 9;
    updated.t_end += 500;
    const cap = new TextEncoder().encode(JSON.stringify([like, updated])).length + 1;
    const spool = queue(500, cap);
    await spool.enqueueMany([like, item]);
    await spool.enqueueMany([updated, view(10, generic)]);
    expect(await spool.list()).toEqual([like, updated]);
    expect(await spool.lost()).toBe(1);
  });

  it('retains the latest complete pair before orphan actions and links', async () => {
    const spool = queue(2);
    const older = view(1, generic);
    const latest = view(4, generic);
    const save = action(latest, 6, 'save');
    await spool.enqueueMany([older, action(older, 3), latest, save, action(view(7, generic), 9)]);
    expect(await spool.list()).toEqual([latest, save]);
  });

  it.each(['item_ref', 'visit_id', 'profile_ref', 'page_ref', 'item_url'] as const)(
    'does not borrow the same sequence from a different %s', async (field) => {
      const spool = queue(2);
      const old = view(1, generic);
      const like = action(old, 3);
      const other = view(4, generic);
      const mismatch = action(other, 6);
      mismatch.context[field] += 'f';
      await spool.enqueueMany([old, like, other, mismatch]);
      expect(await spool.list()).toEqual([old, like]);
    },
  );

  it('never restores a withdrawn item or bypasses the delivery predicate', async () => {
    const spool = queue(2);
    const item = view(1, generic);
    const like = action(item, 3);
    await spool.enqueueMany([item, like, view(5, generic)]);
    expect(await spool.removeBySourceId(item.provenance.source_id)).toBe(true);
    await spool.enqueueMany([view(6, generic), view(8, generic)]);
    const sent: BrowserRawEvent[] = [];
    await spool.flush(async events => { sent.push(...events); return true; }, 2, event => event.kind !== like.kind);
    expect(sent).toEqual([view(8, generic)]);
    expect(await spool.list()).toEqual([like]);
  });
});

it('distinguishes a feed and generic view sharing a sequence and preserves explicit captures', async () => {
  const spool = queue(3);
  const feed = view(1);
  const generic = view(1, true);
  const like = action(feed, 3);
  const explicit = view(9);
  explicit.kind = 'page_pin';
  await spool.enqueueMany([explicit, feed, like, generic]);
  expect(await spool.list()).toEqual([explicit, feed, like]);
});

it('acknowledges only the exact revision retained by this write, even when the queue is nonempty', async () => {
  const spool = queue(1);
  const pin = view(1);
  pin.kind = 'page_pin';
  await spool.enqueue(pin);
  expect(await spool.enqueueWithReceipt([view(2)])).toEqual({ queued: 1, retained: 0 });
  const stale = structuredClone(pin);
  stale.context.capture_seq = 1;
  expect(await spool.enqueueWithReceipt([stale])).toEqual({ queued: 1, retained: 0 });
  expect(await spool.list()).toEqual([pin]);
  expect(await spool.enqueueWithReceipt([pin])).toEqual({ queued: 1, retained: 1 });
});

it('preserves a queued snapshot when a larger revision cannot fit by itself', async () => {
  const spool = queue(2, 1500);
  const before = view(1);
  const after = structuredClone(before);
  after.context.capture_seq = 3;
  after.content.text = '文'.repeat(1000);
  await spool.enqueue(before);
  expect(await spool.enqueueWithReceipt([after])).toEqual({ queued: 1, retained: 0 });
  expect(await spool.list()).toEqual([before]);
  expect(await spool.lost()).toBe(1);
});

it('retains a manual note and a manual clip ahead of later automatic captures', async () => {
  const spool = queue(2);
  const note = view(1);
  note.kind = 'content_note';
  const clip = view(2);
  clip.kind = 'excerpt';
  clip.context.curation_tier = 'pinned';
  const page = view(3);
  page.kind = 'page_read';
  await spool.enqueueMany([note, clip, page]);
  expect(await spool.list()).toEqual([note, clip]);
});
