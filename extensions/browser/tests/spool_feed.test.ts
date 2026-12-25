import { describe, expect, it, vi } from 'vitest';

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

function backing() {
  const stored = new Map<string, unknown>();
  return {
    writes: 0,
    fail: false,
    async get(key: string) { return structuredClone(stored.get(key)); },
    async set(key: string, value: unknown) {
      if (this.fail) throw new Error('storage unavailable');
      this.writes++;
      stored.set(key, structuredClone(value));
    },
  };
}

describe('durable send and withdrawal boundary', () => {
  it('marks the batch before starting transport and never sends a local marker', async () => {
    const db = backing();
    const spool = new EventSpool(db);
    const [first, other] = [view(1), view(2)];
    await spool.enqueueMany([first, other]);
    await spool.flush(async batch => {
      expect(batch).toEqual([first]);
      const recovered = new EventSpool(db);
      expect(await recovered.list()).toEqual([first, other]);
      expect((await recovered.withdraw(first.provenance.source_id)).needsReceipt).toBe(true);
      expect((await recovered.withdraw(other.provenance.source_id)).needsReceipt).toBe(false);
      return false;
    }, 1);
    expect(await spool.list()).toEqual([]);
  });

  it('does not start transport when the marker cannot be persisted', async () => {
    const db = backing();
    const spool = new EventSpool(db);
    const item = view(1);
    await spool.enqueue(item);
    db.fail = true;
    let sent = false;
    await expect(spool.flush(async () => { sent = true; return true; })).rejects.toThrow('storage');
    expect(sent).toBe(false);
    expect(await spool.list()).toEqual([item]);
  });

  it.each([true, false, 'unconfirmed'] as const)(
    'carries uncertainty across a concurrent revision and %s', async result => {
      const db = backing();
      const spool = new EventSpool(db);
      const item = view(1);
      const next = structuredClone(item);
      next.context.capture_seq = 7;
      await spool.enqueue(item);
      await spool.flush(async batch => {
        expect(batch).toEqual([item]);
        await spool.enqueue(next);
        return result;
      });
      expect(await spool.list()).toEqual([next]);
      expect((await new EventSpool(db).withdraw(item.provenance.source_id)).needsReceipt).toBe(true);
    },
  );

  it('requires deletion receipts for peers of a split mixed tombstone batch', async () => {
    const spool = queue(10);
    const [first, peer] = [view(1), view(2)];
    await spool.enqueueMany([first, peer]);
    const result = await spool.flush(async batch => {
      if (batch.length > 1) return 'deleted';
      expect(batch).toEqual([first]);
      expect((await spool.withdraw(peer.provenance.source_id)).needsReceipt).toBe(true);
      return 'deleted';
    });
    expect(result).toEqual({ sent: 0, remaining: 0 });
  });

  it.each(['stale', 'oversize'])('retains prior content and uncertainty for %s revisions', async kind => {
    const spool = queue(10, 1500);
    const item = view(1);
    const replacement = structuredClone(item);
    replacement.context.capture_seq = kind === 'stale' ? 1 : 5;
    if (kind === 'oversize') replacement.content.text = 'x'.repeat(2000);
    await spool.enqueue(item);
    expect(await spool.enqueueWithReceipt([replacement], true)).toEqual({ queued: 1, retained: 0 });
    expect(await spool.list()).toEqual([item]);
    expect((await spool.withdraw(item.provenance.source_id)).needsReceipt).toBe(true);
  });

  it.each(['not_sent', 'rejected'] as const)('restores only previously local entries on %s', async result => {
    const spool = queue(10);
    const [first, prior] = [view(1), view(2)];
    await spool.enqueue(first);
    await spool.enqueueWithReceipt([prior], true);
    await spool.flush(async () => result);
    expect((await spool.withdraw(first.provenance.source_id)).needsReceipt).toBe(false);
    expect((await spool.withdraw(prior.provenance.source_id)).needsReceipt).toBe(true);
  });

  it('marks direct sends idempotently and preserves that mark after a concurrent rejection', async () => {
    const db = backing();
    const spool = new EventSpool(db);
    const item = view(1);
    const id = item.provenance.source_id;
    await spool.markPending(id);
    expect(db.writes).toBe(0);
    await spool.enqueue(item);
    await spool.flush(async () => {
      await spool.markPending(id);
      return 'rejected';
    });
    const count = db.writes;
    await spool.markPending(id);
    expect(db.writes).toBe(count);
    expect(await spool.list()).toEqual([item]);
    expect((await new EventSpool(db).withdraw(id)).needsReceipt).toBe(true);
  });
});

it.each([false, 'unconfirmed'] as const)('keeps the retry position after a transient %s', async result => {
  const db = backing();
  const events = Array.from({ length: 20 }, (_, i) => view(i + 1));
  const spool = new EventSpool(db);
  await spool.enqueueMany(events);
  await spool.flush(async () => 'rejected', 1);
  let paused: BrowserRawEvent | undefined;
  await new EventSpool(db).flush(async batch => { paused = batch[0]; return result; }, 1);
  expect(paused).toEqual(events[12]);
  await new EventSpool(db).flush(async batch => { expect(batch[0]).toEqual(paused); return false; }, 1);
});

it('keeps text and paired evidence ahead of content-free page activities', async () => {
  const spool = queue(3);
  const page = view(1);
  page.kind = 'page_read';
  const item = view(2);
  const reaction = action(item, 4);
  const noise = [view(5), view(6), view(7)];
  for (const event of noise) {
    event.kind = 'page_activity';
    event.content.text = '';
  }
  await spool.enqueueMany([page, item, reaction, ...noise]);
  expect(await spool.list()).toEqual([page, item, reaction]);
  expect(await spool.lost()).toBe(3);
});

it('does not evict a full-cap payload to make room for local receipt metadata', async () => {
  const item = view(1);
  const cap = new TextEncoder().encode(JSON.stringify([item])).length + 1;
  const spool = queue(1, cap);
  await spool.enqueue(item);
  await spool.flush(async () => false);
  expect(await spool.enqueueWithReceipt([item], true)).toEqual({ queued: 1, retained: 1 });
  expect(await spool.list()).toEqual([item]);
  expect(await spool.lost()).toBe(0);
});

it('does not rewrite the entire queue at every level of a rejected batch split', async () => {
  const db = backing();
  const spool = new EventSpool(db);
  const records = Array.from({ length: 25 }, (_, i) => view(i + 1));
  await spool.enqueueMany(records);
  db.writes = 0;
  await spool.flush(async () => 'rejected');
  // Preflight mark, cleanup and a single resume offset.
  expect(db.writes).toBeLessThanOrEqual(3);
  expect((await spool.withdraw(records[0].provenance.source_id)).needsReceipt).toBe(false);
});

it('inherits a live receipt obligation when pressure evicts a revision before its replacement', async () => {
  const spool = queue(1);
  const first = view(1);
  const revision = structuredClone(first);
  revision.context.capture_seq = 9;
  await spool.enqueue(first);
  await spool.flush(async () => {
    await spool.enqueue(view(2));
    await spool.enqueue(revision);
    return true;
  });
  expect(await spool.list()).toEqual([revision]);
  expect((await spool.withdraw(first.provenance.source_id)).needsReceipt).toBe(true);
});

it('only defers an explicitly rejected revision for one minute in the same worker', async () => {
  const clock = vi.spyOn(Date, 'now').mockReturnValue(1000);
  try {
    const spool = queue(2);
    const item = view(1);
    await spool.enqueue(item);
    await spool.flush(async () => 'rejected');
    clock.mockReturnValue(60_999);
    expect(await spool.flush(async () => true)).toEqual({ sent: 0, remaining: 1 });
    clock.mockReturnValue(61_000);
    expect(await spool.flush(async () => true)).toEqual({ sent: 1, remaining: 0 });
  } finally {
    clock.mockRestore();
  }
});

it('cleans only rejected peers when a split batch stops at an unconfirmed send', async () => {
  const spool = queue(3);
  const [rejected, uncertain, neverSent] = [view(1), view(2), view(3)];
  await spool.enqueueMany([rejected, uncertain, neverSent]);
  await spool.flush(async batch => {
    if (batch.length > 1 || batch[0].context.capture_seq === rejected.context.capture_seq) return 'rejected';
    return 'unconfirmed';
  });
  expect((await spool.withdraw(rejected.provenance.source_id)).needsReceipt).toBe(false);
  expect((await spool.withdraw(uncertain.provenance.source_id)).needsReceipt).toBe(true);
  expect((await spool.withdraw(neverSent.provenance.source_id)).needsReceipt).toBe(false);
});

it('retains uncertainty if a sender throws and skips marker rewrites on retry', async () => {
  const db = backing();
  const spool = new EventSpool(db);
  const item = view(1);
  await spool.enqueue(item);
  await expect(spool.flush(async () => { throw new Error('connection reset'); })).rejects.toThrow('reset');
  const count = db.writes;
  await new EventSpool(db).flush(async batch => {
    expect(batch).toEqual([item]);
    return false;
  });
  expect(db.writes).toBe(count);
  expect((await spool.withdraw(item.provenance.source_id)).needsReceipt).toBe(true);
});

it('retains the next candidate across a fully paused alarm and a worker restart', async () => {
  const db = backing();
  const events = Array.from({ length: 16 }, (_, i) => view(i + 1));
  const spool = new EventSpool(db);
  await spool.enqueueMany(events);
  await spool.flush(async () => 'rejected', 1);
  const paused = vi.fn(async () => true);
  await spool.flush(paused, 1, () => false);
  expect(paused).not.toHaveBeenCalled();
  const resumed = vi.fn(async (_batch: BrowserRawEvent[]) => false);
  await new EventSpool(db).flush(resumed, 1);
  expect(resumed.mock.calls[0][0]).toEqual([events[12]]);
});

it('keeps an unsent peer locally undoable during a rejected batch split', async () => {
  const spool = queue(10);
  const [first, peer] = [view(1), view(2)];
  await spool.enqueueMany([first, peer]);
  await spool.flush(async batch => {
    if (batch.length > 1) return 'rejected';
    expect(batch).toEqual([first]);
    expect((await spool.withdraw(peer.provenance.source_id)).needsReceipt).toBe(false);
    return 'rejected';
  });
});
