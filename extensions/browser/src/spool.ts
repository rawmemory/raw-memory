/**
 * Durable offline spool queue for Browser MV3 Extension.
 * Persists unsent events into storage (capped with LRU eviction) and flushes in
 * batches whenever Context Hub v2 is reachable on localhost.
 */

import { storeQueue } from './queue_storage';
import { keepPriorRestriction } from './observation_privacy';
import type { BrowserRawEvent } from './types';

export interface KeyValueStorage {
  get(key: string): Promise<unknown>;
  set(key: string, value: unknown, bytes?: number): Promise<void>;
}

export const SPOOL_STORAGE_KEY = 'context_hub_event_spool_v1';
export const MAX_SPOOL_EVENTS = 500;
// Leave room in chrome.storage.local for settings and other extension data.
// This cap is for event payloads. The local receipt bit adds at most 21
// serialized bytes per entry (10,500 bytes at the default item limit).
export const MAX_SPOOL_BYTES = 6 * 1024 * 1024;
const REJECTION_BUDGET = 12;
const RETRY_OFFSET = SPOOL_STORAGE_KEY + '_retry_offset';

// Persist ambiguity alongside the affected entry only. Never send this local
// delivery state to the Hub or expose it in a public event.
type Entry = BrowserRawEvent & { _needsReceipt?: true };
function eventOnly(entry: Entry): BrowserRawEvent {
  const { _needsReceipt, ...event } = entry;
  return event;
}

function priority(item: BrowserRawEvent) {
  if (item.kind === 'content_note' || item.kind === 'page_pin' || item.context.curation_tier === 'pinned') return 3;
  if (item.kind === 'object_view' || item.kind === 'media_progress' || item.kind === 'feed_view' ||
      item.kind === 'reading_progress' || item.kind === 'page_activity') return 0;
  if (item.kind === 'link_follow' || item.kind === 'object_action' || item.kind === 'feed_reaction') return 1;
  return 2;
}

// A reaction carries no text. Under pressure, reserve space for its exact
// exposure as well. Source IDs identify the exposure even after a checkpoint
// replaced its capture_seq or reordered it relative to the click.
function trimOverflow(items: BrowserRawEvent[], sizes: number[], maxItems: number, maxBytes: number) {
  const views = new Map<string, number>();
  const keep = new Set<number>();
  let room = maxBytes - 2;
  const take = (i: number) => {
    if (keep.size >= maxItems || sizes[i] > room || keep.has(i)) return;
    room -= sizes[i];
    keep.add(i);
  };

  // Reserve space for user actions before automatic reads, even recent ones.
  for (let i = items.length - 1; i >= 0; i--) {
    const item = items[i];
    if (item.kind === 'feed_view' || item.kind === 'object_view') views.set(item.provenance.source_id, i);
    if (priority(item) === 3) take(i);
  }
  for (let i = items.length - 1; i >= 0 && keep.size < maxItems; i--) {
    if (priority(items[i]) === 2) take(i);
  }
  for (let i = items.length - 1; i >= 0 && keep.size < maxItems; i--) {
    const item = items[i];
    if (item.kind !== 'feed_reaction' && item.kind !== 'object_action') continue;
    const feed = item.kind === 'feed_reaction';
    const a = item.context;
    if (!a.visit_id || !a.item_ref || !a.view_seq || !Number.isSafeInteger(a.view_seq) || a.view_seq < 1) continue;
    const j = views.get('mv3:' + a.visit_id + (feed ? '#view-' : '#object-') + a.view_seq);
    if (j === undefined || items[j].kind !== (feed ? 'feed_view' : 'object_view')) continue;
    const v = items[j].context;
    if (a.visit_id !== v.visit_id || a.profile_ref !== v.profile_ref || a.page_ref !== v.page_ref ||
        a.item_ref !== v.item_ref || a.item_url !== v.item_url ||
        a.item_type !== v.item_type || a.object_source !== v.object_source) continue;
    if (!keep.has(j)) {
      if (keep.size + 2 > maxItems || sizes[i] + sizes[j] > room) continue;
      take(j);
    }
    take(i);
  }
  // Use any remaining space for standalone actions, then passive events.
  // A missing view may already have been delivered or explicitly withdrawn.
  for (let rank = 1; rank >= 0; rank--) {
    for (let i = items.length - 1; i >= 0 && keep.size < maxItems; i--) {
      if (priority(items[i]) === rank) take(i);
    }
  }
  return items.filter((_event, i) => keep.has(i));
}

// An explicit item rejection must not block unrelated visits. A transport
// failure stops this run. Tombstones leave the queue without a success count.
type Delivery = boolean | 'rejected' | 'deleted' | 'unconfirmed' | 'not_sent';
type BatchSender = (batch: BrowserRawEvent[]) => Promise<Delivery>;

export class EventSpool {
  private readonly storage: KeyValueStorage;
  private readonly maxItems: number;

  private readonly deferred = new Map<string, number>();

  constructor(storage: KeyValueStorage, maxItems = MAX_SPOOL_EVENTS,
              private readonly maxBytes = MAX_SPOOL_BYTES) {
    this.storage = storage;
    this.maxItems = maxItems;
  }

  private async entries(): Promise<Entry[]> {
    const raw = await this.storage.get(SPOOL_STORAGE_KEY);
    if (raw === undefined) return [];
    if (!Array.isArray(raw) || raw.some(item => !item?.provenance?.source_id || !item.context)) {
      throw new Error('Unreadable offline queue');
    }
    return raw;
  }

  async list(): Promise<BrowserRawEvent[]> {
    return (await this.entries()).map(eventOnly);
  }

  private writes: Promise<unknown> = Promise.resolve();
  private flushing?: Promise<{ sent: number; remaining: number }>;
  private sending?: { ids: Set<string>; done: Promise<Delivery> };
  private readonly direct = new Set<{
    ids: string[]; cancel: () => boolean; done: Promise<unknown>;
  }>();
  private readonly withdrawn = new Set<string>();
  // Newly marked entries can be restored to local-only after an explicit
  // rejection. Share one cleanup across recursive splits of a rejected batch.
  private readonly provisional = new Set<string>();

  // Chrome storage has no compare-and-swap. All writers live in one worker.
  private update<T>(write: () => Promise<T>): Promise<T> {
    const next = this.writes.then(write, write);
    this.writes = next.catch(() => {});
    return next;
  }

  async lost(): Promise<number> {
    return Number(await this.storage.get(SPOOL_STORAGE_KEY + '_lost')) || 0;
  }

  clear(): Promise<void> {
    return this.update(async () => {
      this.deferred.clear();
      this.provisional.clear();
      for (const active of this.direct) active.cancel();
      this.withdrawn.clear();
      await this.storage.set(SPOOL_STORAGE_KEY, []);
      await this.storage.set(RETRY_OFFSET, 0);
      await this.storage.set(SPOOL_STORAGE_KEY + '_lost', 0);
    });
  }

  enqueue(event: BrowserRawEvent): Promise<number> {
    return this.enqueueMany([event]);
  }

  async enqueueMany(events: BrowserRawEvent[]): Promise<number> {
    return (await this.enqueueWithReceipt(events)).queued;
  }

  enqueueWithReceipt(events: BrowserRawEvent[], uncertain = false) {
    return this.update(() => this.put(events, uncertain));
  }

  // A direct POST may commit a newer revision of an already queued source.
  // Keep the queued copy intact and avoid a write for new or marked sources.
  markPending(sourceId: string): Promise<BrowserRawEvent['privacy']> {
    return this.update(async () => {
      this.provisional.delete(sourceId);
      const entries = await this.entries();
      const entry = entries.find(it => it.provenance.source_id === sourceId);
      if (!entry || entry._needsReceipt) return entry?.privacy;
      entry._needsReceipt = true;
      await this.storage.set(SPOOL_STORAGE_KEY, entries);
      return entry.privacy;
    });
  }

  private async put(events: BrowserRawEvent[], uncertain: boolean) {
    const items = await this.entries();
    const incoming = new Set<Entry>();
    const encoder = new TextEncoder();
    const sizes = new Map<BrowserRawEvent, number>();
    const sizeOf = (event: Entry) => {
      const size = sizes.get(event) ?? encoder.encode(JSON.stringify(event._needsReceipt ? eventOnly(event) : event)).length + 1;
      sizes.set(event, size);
      return size;
    };
    let lost = 0;
    const byId = new Map(items.map(it => [it.provenance.source_id, it]));
    for (const event of events) {
      const id = event.provenance.source_id;
      // A delayed credential check or failed direct delivery can finish
      // after the user has already withdrawn this exact observation.
      if (this.withdrawn.has(id)) continue;
      const before = byId.get(id);
      // Even an unusable snapshot can be evidence of a previous remote write.
      if (uncertain) {
        this.provisional.delete(id);
        if (before && !before._needsReceipt) byId.set(id, { ...before, _needsReceipt: true });
      }
      if (before && (before.context.capture_seq ?? 0) > (event.context.capture_seq ?? 0)) continue;
      // An oversize upgrade must not evict the last deliverable revision.
      const needsReceipt = uncertain || before?._needsReceipt || this.sending?.ids.has(id);
      const next = keepPriorRestriction(event, before?.privacy);
      const entry: Entry = needsReceipt ? { ...next, _needsReceipt: true } : next;
      if (sizeOf(entry) + 2 > this.maxBytes) {
        lost++;
        continue;
      }
      byId.delete(id);
      byId.set(id, entry);
      incoming.add(entry);
    }
    const filtered = [...byId.values()];
    const lengths = filtered.map(sizeOf);
    const bytes = 2 + lengths.reduce((a, b) => a + b, 0);
    const trimmed = filtered.length > this.maxItems || bytes > this.maxBytes
      ? trimOverflow(filtered, lengths, this.maxItems, this.maxBytes) : filtered;
    const storedBytes = trimmed === filtered ? bytes : encoder.encode(JSON.stringify(trimmed)).length;
    try {
      await this.storage.set(SPOOL_STORAGE_KEY, trimmed, storedBytes);
    } catch (error) {
      // The previous queue is intact. Surface only new items that were not retained.
      await this.recordLoss(events.length);
      throw error;
    }
    lost += filtered.length - trimmed.length;
    if (lost) await this.recordLoss(lost);
    // Compute under the write lock, before a drain or withdrawal. Matching
    // just the source ID could acknowledge a different revision.
    return { queued: trimmed.length, retained: trimmed.filter(item => incoming.has(item)).length };
  }

  private async recordLoss(count: number) {
    try {
      await this.storage.set(SPOOL_STORAGE_KEY + '_lost', await this.lost() + count);
    } catch {
      // A full store may reject the counter too. Never change an actual write receipt.
    }
  }

  removeBySourceId(sourceId: string): Promise<boolean> {
    return this.update(async () => (await this.remove(sourceId)).removed);
  }

  // Register a direct write before its health probe. Cancellation before
  // submit must not write. Once submitted, wait for the bounded POST even
  // if its acknowledgement is lost. Never requeue an interrupted action.
  async sendDirect<T>(ids: string[], send: (submit: () => boolean) => Promise<T>): Promise<T | undefined> {
    if (ids.some(id => this.withdrawn.has(id))) return;
    let cancelled = false, submitted = false;
    const done = Promise.resolve().then(() => send(() => {
      if (cancelled) return false;
      submitted = true;
      return true;
    }));
    const request = { ids, cancel: () => { cancelled = true; return submitted; }, done };
    this.direct.add(request);
    try {
      const result = await done;
      if (!cancelled) return result;
    } finally {
      this.direct.delete(request);
    }
  }

  // Withdrawal and starting a batch share the same serialization boundary.
  // Wait outside the write lock, and only for requests carrying this clip.
  async withdraw(sourceId: string) {
    // A repeated clip after undo has a new ID. Keep delayed callbacks for
    // the old ID from initiating another direct delivery in this worker.
    this.withdrawn.add(sourceId);
    if (this.withdrawn.size > MAX_SPOOL_EVENTS) this.withdrawn.delete(this.withdrawn.values().next().value!);
    const posted = [...this.direct].filter(item => item.ids.includes(sourceId) && item.cancel());
    const { removed, uncertain, pending } = await this.update(async () => {
      const pending = this.sending?.ids.has(sourceId) ? this.sending.done : undefined;
      return { pending, ...await this.remove(sourceId) };
    });
    const result = pending && await pending.catch(() => false);
    await Promise.allSettled(posted.map(item => item.done));
    const attempted = !!pending && result !== 'not_sent' && result !== 'rejected';
    return { removed, needsReceipt: uncertain || attempted || posted.length > 0 };
  }

  private async remove(sourceId: string) {
    const items = await this.entries();
    const removed = items.find(it => it.provenance.source_id === sourceId);
    if (removed) await this.storage.set(SPOOL_STORAGE_KEY, items.filter(it => it !== removed));
    // A rejected split leaves a provisional marker on siblings until the
    // drain ends. Only this worker can prove they were never accepted.
    const provisional = this.provisional.delete(sourceId);
    return { removed: !!removed, uncertain: !!removed?._needsReceipt && !provisional };
  }

  flush(
    sender: BatchSender,
    batchSize = 25,
    eligible: (event: BrowserRawEvent) => boolean = () => true,
  ): Promise<{ sent: number; remaining: number }> {
    if (!this.flushing) {
      this.flushing = this.drain(sender, Math.max(1, batchSize), eligible)
        .finally(() => { this.provisional.clear(); this.flushing = undefined; });
    }
    return this.flushing;
  }

  private async drain(
    sender: BatchSender,
    batchSize: number,
    eligible: (event: BrowserRawEvent) => boolean,
  ) {
    const revision = (ev: BrowserRawEvent) => ev.provenance.source_id + ':' + ev.context.capture_seq;
    const now = Date.now();
    for (const [id, until] of this.deferred) if (until <= now) this.deferred.delete(id);
    const queue = await this.list();
    // Chrome may retire the worker before the next alarm. Keep only an
    // ordinal, never another copy of event IDs, and preserve eviction order.
    const index = Number(await this.storage.get(RETRY_OFFSET));
    const start = Number.isSafeInteger(index) && index > 0 && index < queue.length ? index : 0;
    const items = queue.slice(start).concat(queue.slice(0, start))
      .filter(ev => !this.deferred.has(revision(ev)) && eligible(ev));
    // A fully paused or deferred alarm cannot advance the retry cursor.
    let resumeAt = !items.length && start ? queue[start].provenance.source_id : undefined;
    let sent = 0, rejected = 0;
    const deliver = async (batch: BrowserRawEvent[]): Promise<boolean> => {
      // A policy failure or an older Hub must not cause a retry storm.
      if (rejected >= REJECTION_BUDGET) {
        resumeAt = batch[0].provenance.source_id;
        return false;
      }
      const wanted = new Set(batch.map(item => item.provenance.source_id));
      const request = await this.update(async () => {
        const entries = await this.entries();
        const current = new Map(entries.filter(item => wanted.has(item.provenance.source_id))
          .map(item => [JSON.stringify(eventOnly(item)), item]));
        let changed = false;
        const acknowledged = new Set<string>();
        const chunk = batch.filter(item => {
          if (!eligible(item)) return false;
          const snapshot = JSON.stringify(item);
          const entry = current.get(snapshot);
          if (!entry) return false;
          acknowledged.add(snapshot);
          if (!entry._needsReceipt) {
            entry._needsReceipt = true;
            this.provisional.add(item.provenance.source_id);
            changed = true;
          }
          return true;
        });
        if (!chunk.length) return;
        // Persist before starting transport. A worker can stop before any
        // acknowledgement, and a newer revision must inherit this obligation.
        if (changed) await this.storage.set(SPOOL_STORAGE_KEY, entries);
        const done = Promise.resolve().then<Delivery>(() => chunk.every(eligible) ? sender(chunk) : 'not_sent');
        this.sending = { ids: new Set(chunk.map(item => item.provenance.source_id)), done };
        return { chunk, acknowledged, done };
      });
      if (!request) return true;
      const { chunk, acknowledged, done } = request;
      try {
        const result = await done;
        // Only an explicit rejection or a policy stop proves this request
        // did not commit. A mixed tombstone reply may include accepted peers.
        if (result !== 'not_sent' && result !== 'rejected') {
          for (const entry of chunk) this.provisional.delete(entry.provenance.source_id);
        }
        if (result === false || result === 'unconfirmed' || result === 'not_sent') {
          resumeAt = chunk[0].provenance.source_id;
          return false;
        }
        if (result === 'rejected' || result === 'deleted') {
          if (result === 'rejected') rejected++;
          if (chunk.length > 1) {
            const mid = Math.floor(chunk.length / 2);
            return await deliver(chunk.slice(0, mid)) && await deliver(chunk.slice(mid));
          }
          if (result === 'rejected') {
            this.deferred.set(revision(chunk[0]), Date.now() + 60_000);
            if (this.deferred.size > this.maxItems) this.deferred.delete(this.deferred.keys().next().value!);
            return true;
          }
        } else {
          sent += chunk.length;
        }
        // Never hold the write lock over the network. Keep newer revisions and
        // newly arrived events, and do not restore concurrently revoked clips.
        await this.update(async () => {
          const rest = (await this.entries()).filter(item =>
            !wanted.has(item.provenance.source_id) || !acknowledged.has(JSON.stringify(eventOnly(item))));
          await this.storage.set(SPOOL_STORAGE_KEY, rest);
        });
        return true;
      } finally {
        if (this.sending?.done === done) this.sending = undefined;
      }
    };
    for (let i = 0; i < items.length; i += batchSize) {
      if (!await deliver(items.slice(i, i + batchSize))) break;
    }
    return this.update(async () => {
      const rest = await this.entries();
      if (this.provisional.size) {
        let changed = false;
        for (const entry of rest) {
          if (entry._needsReceipt && this.provisional.has(entry.provenance.source_id)) {
            delete entry._needsReceipt;
            changed = true;
          }
        }
        if (changed) await this.storage.set(SPOOL_STORAGE_KEY, rest);
      }
      const offset = resumeAt ? Math.max(0, rest.findIndex(it => it.provenance.source_id === resumeAt)) : 0;
      if (offset !== (index || 0)) await this.storage.set(RETRY_OFFSET, offset);
      return { sent, remaining: rest.length };
    });
  }
}

export function chromeLocalStorageAdapter(): KeyValueStorage {
  return {
    async get(key: string): Promise<unknown> {
      const obj = await chrome.storage.local.get(key);
      return obj[key];
    },
    async set(key: string, value: unknown, bytes?: number): Promise<void> {
      if (!__READER_STORE__ && bytes !== undefined) return storeQueue(key, value, bytes);
      await chrome.storage.local.set({ [key]: value });
    },
  };
}
