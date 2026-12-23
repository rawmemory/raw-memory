/**
 * Durable offline spool queue for Browser MV3 Extension.
 * Persists unsent events into storage (capped with LRU eviction) and flushes in
 * batches whenever Context Hub v2 is reachable on localhost.
 */

import type { BrowserRawEvent } from './types';

export interface KeyValueStorage {
  get(key: string): Promise<unknown>;
  set(key: string, value: unknown): Promise<void>;
}

export const SPOOL_STORAGE_KEY = 'context_hub_event_spool_v1';
export const MAX_SPOOL_EVENTS = 500;

// An explicit item rejection must not block unrelated visits. A transport
// failure stops this run. Tombstones leave the queue without a success count.
type Delivery = boolean | 'rejected' | 'deleted';
type BatchSender = (batch: BrowserRawEvent[]) => Promise<Delivery>;

export class EventSpool {
  private readonly storage: KeyValueStorage;
  private readonly maxItems: number;

  constructor(storage: KeyValueStorage, maxItems = MAX_SPOOL_EVENTS) {
    this.storage = storage;
    this.maxItems = maxItems;
  }

  async list(): Promise<BrowserRawEvent[]> {
    const raw = await this.storage.get(SPOOL_STORAGE_KEY);
    return Array.isArray(raw) ? (raw as BrowserRawEvent[]) : [];
  }

  private writes: Promise<unknown> = Promise.resolve();
  private flushing?: Promise<{ sent: number; remaining: number }>;

  // Chrome storage has no compare-and-swap. All writers live in one worker.
  private update<T>(write: () => Promise<T>): Promise<T> {
    const next = this.writes.then(write, write);
    this.writes = next.catch(() => {});
    return next;
  }

  async lost(): Promise<number> {
    return Number(await this.storage.get(SPOOL_STORAGE_KEY + '_lost')) || 0;
  }

  enqueue(event: BrowserRawEvent): Promise<number> {
    return this.update(() => this.put(event));
  }

  private async put(event: BrowserRawEvent): Promise<number> {
    const items = await this.list();
    const before = items.find(it => it.provenance.source_id === event.provenance.source_id);
    if (before && (before.context.capture_seq ?? 0) > (event.context.capture_seq ?? 0)) return items.length;
    const filtered = items.filter((it) => it.provenance.source_id !== event.provenance.source_id);
    filtered.push(event);
    const trimmed =
      filtered.length > this.maxItems ? filtered.slice(filtered.length - this.maxItems) : filtered;
    if (filtered.length > trimmed.length) {
      await this.storage.set(SPOOL_STORAGE_KEY + '_lost', await this.lost() + filtered.length - trimmed.length);
    }
    await this.storage.set(SPOOL_STORAGE_KEY, trimmed);
    return trimmed.length;
  }

  removeBySourceId(sourceId: string): Promise<boolean> {
    return this.update(() => this.remove(sourceId));
  }

  private async remove(sourceId: string): Promise<boolean> {
    if (!sourceId) return false;
    const items = await this.list();
    const filtered = items.filter((it) => it.provenance.source_id !== sourceId);
    if (filtered.length === items.length) {
      return false;
    }
    await this.storage.set(SPOOL_STORAGE_KEY, filtered);
    return true;
  }

  flush(
    sender: BatchSender,
    batchSize = 25,
    eligible: (event: BrowserRawEvent) => boolean = () => true,
  ): Promise<{ sent: number; remaining: number }> {
    if (!this.flushing) {
      this.flushing = this.drain(sender, Math.max(1, batchSize), eligible)
        .finally(() => { this.flushing = undefined; });
    }
    return this.flushing;
  }

  private async drain(
    sender: BatchSender,
    batchSize: number,
    eligible: (event: BrowserRawEvent) => boolean,
  ) {
    const items = (await this.list()).filter(eligible);
    let sent = 0;
    const deliver = async (batch: BrowserRawEvent[]): Promise<boolean> => {
      const wanted = new Set(batch.map(item => item.provenance.source_id));
      const current = new Set((await this.list())
        .filter(item => wanted.has(item.provenance.source_id)).map(item => JSON.stringify(item)));
      const chunk = batch.filter(item => eligible(item) && current.has(JSON.stringify(item)));
      if (!chunk.length) return true;
      const result = await sender(chunk);
      if (result === false) return false;
      if (result === 'rejected' || result === 'deleted') {
        if (chunk.length > 1) {
          const mid = Math.floor(chunk.length / 2);
          return await deliver(chunk.slice(0, mid)) && await deliver(chunk.slice(mid));
        }
        if (result === 'rejected') return true;
      } else {
        sent += chunk.length;
      }
      const acknowledged = new Set(chunk.map(item => JSON.stringify(item)));
      // Never hold the write lock over the network. Keep newer revisions and
      // newly arrived events, and do not restore concurrently revoked clips.
      await this.update(async () => {
        const rest = (await this.list()).filter(item =>
          !wanted.has(item.provenance.source_id) || !acknowledged.has(JSON.stringify(item)));
        await this.storage.set(SPOOL_STORAGE_KEY, rest);
      });
      return true;
    };
    for (let i = 0; i < items.length; i += batchSize) {
      if (!await deliver(items.slice(i, i + batchSize))) break;
    }
    return { sent, remaining: (await this.list()).length };
  }
}

export function chromeLocalStorageAdapter(): KeyValueStorage {
  return {
    async get(key: string): Promise<unknown> {
      const obj = await chrome.storage.local.get(key);
      return obj[key];
    },
    async set(key: string, value: unknown): Promise<void> {
      await chrome.storage.local.set({ [key]: value });
    },
  };
}
