import { afterEach, describe, expect, it, vi } from 'vitest';
import { AI_HOSTS, siteEnabled } from '../src/ai_routes';
import { admissible } from '../src/observations';
import { storeQueue } from '../src/queue_storage';
import { chromeLocalStorageAdapter, EventSpool, SPOOL_STORAGE_KEY } from '../src/spool';
import { parseSettings, type BrowserRawEvent } from '../src/types';

afterEach(() => vi.unstubAllGlobals());

describe('one extension, separate capture policies', () => {
  it('upgrades existing settings without grant changes and isolates every supported host', () => {
    const web = parseSettings({ trackFeed: false, trackReading: false, blockedDomains: ['private.example'] })!;
    expect(web.aiSites).toEqual([]);
    expect(web.aiImages).toBe(false);
    for (const [site, hosts] of Object.entries(AI_HOSTS)) {
      const enabled = parseSettings({ ...web, aiSites: [site] })!;
      for (const host of hosts) {
        const url = 'https://' + host + '/';
        expect(admissible(url, web)).toBe(false);
        expect(siteEnabled(url, web)).toBe(false);
        expect(siteEnabled(url, enabled)).toBe(true);
        expect(admissible(url, enabled)).toBe(false);
        expect(admissible(url + 'share/example', enabled)).toBe(false);
        expect(siteEnabled(url, { ...enabled, blockedDomains: [host] })).toBe(false);
      }
      expect(enabled.trackFeed).toBe(false);
      expect(enabled.trackReading).toBe(false);
      expect(admissible('https://private.example/', enabled)).toBe(false);
      expect(admissible('https://reading.example/', enabled)).toBe(true);
    }
  });

  it('serializes simultaneous large writes against one browser quota', async () => {
    const size = 5 * 1024 * 1024;
    let used = 0;
    const local = {
      QUOTA_BYTES: 2 * size,
      getBytesInUse: async (key: string | null) => key ? 0 : used,
      set: vi.fn(async () => { used += size; }),
    };
    vi.stubGlobal('chrome', { storage: { local } });
    const writes = await Promise.allSettled([
      storeQueue('web', [], size),
      storeQueue('ai', [], size),
    ]);
    expect(writes.map(w => w.status)).toEqual(['fulfilled', 'rejected']);
    expect(local.set).toHaveBeenCalledTimes(1);
  });

  it('retains both old queues on quota pressure, reports the failure and recovers after draining', async () => {
    const MiB = 1024 * 1024;
    const db: Record<string, unknown> = {};
    const getBytesInUse = vi.fn(async (key: string | null) => {
      const size = (k: string) => k in db ? k.length + JSON.stringify(db[k]).length : 0;
      return key ? size(key) : Object.keys(db).reduce((n, k) => n + size(k), 0);
    });
    const local = {
      QUOTA_BYTES: 10 * MiB, getBytesInUse,
      get: async (key: string) => ({ [key]: db[key] }),
      set: async (patch: Record<string, unknown>) => { Object.assign(db, patch); },
    };
    vi.stubGlobal('chrome', { storage: { local } });
    const spool = new EventSpool(chromeLocalStorageAdapter());
    const event = (id: string, size: number) => ({
      kind: 'content_note', provenance: { source_id: id }, content: { text: 'a'.repeat(size) },
      context: { capture_seq: 1 },
    }) as BrowserRawEvent;
    await spool.enqueue(event('original', 64));
    expect(getBytesInUse).not.toHaveBeenCalled();
    const ai = 'raw_ai_local_queue_v1';
    const pending = ['a'.repeat(5 * MiB)];
    await storeQueue(ai, pending, JSON.stringify(pending).length);
    await expect(spool.enqueue(event('new', 5 * MiB))).rejects.toThrow('Shared offline storage');
    expect(db[ai]).toBe(pending);
    expect((await spool.list()).map(e => e.provenance.source_id)).toEqual(['original']);
    expect(await spool.lost()).toBe(1);
    await storeQueue(ai, [], 2);
    await spool.enqueue(event('new', 5 * MiB));
    expect(await spool.list()).toHaveLength(2);
    await expect(storeQueue(ai, pending, JSON.stringify(pending).length)).rejects.toThrow();
    expect(db[ai]).toEqual([]);
    expect(db[SPOOL_STORAGE_KEY]).toHaveLength(2);
  });
});
