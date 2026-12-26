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
    expect(getBytesInUse).toHaveBeenCalled();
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

  it('enforces the 256 KiB reserved buffer even for sub-3 MiB writes when combined storage nears 10 MiB', async () => {
    const MiB = 1024 * 1024;
    const KiB = 1024;
    const db: Record<string, unknown> = {
      // Simulate an existing 8 MiB multi-site history checkpoint footprint.
      raw_ai_history_v1: 'h'.repeat(8 * MiB),
    };
    const getBytesInUse = vi.fn(async (key: string | null) => {
      const size = (k: string) => k in db ? k.length + JSON.stringify(db[k]).length : 0;
      return key ? size(key) : Object.keys(db).reduce((n, k) => n + size(k), 0);
    });
    const local = {
      QUOTA_BYTES: 10 * MiB,
      getBytesInUse,
      get: async (key: string) => ({ [key]: db[key] }),
      set: async (patch: Record<string, unknown>) => { Object.assign(db, patch); },
    };
    vi.stubGlobal('chrome', { storage: { local } });

    // A 1.8 MiB (< 3 MiB!) AI queue write would leave < 256 KiB free and must be rejected.
    const smallAi = ['x'.repeat(1800 * KiB)];
    await expect(
      storeQueue('raw_ai_local_queue_v1', smallAi, JSON.stringify(smallAi).length),
    ).rejects.toThrow('Shared offline storage is full');
    expect(db.raw_ai_local_queue_v1).toBeUndefined();

    // A 1.5 MiB write still leaves > 256 KiB reserved for SETTINGS_KEY / STOPPED.
    const fits = ['x'.repeat(1500 * KiB)];
    await storeQueue('raw_ai_local_queue_v1', fits, JSON.stringify(fits).length);
    expect(db.raw_ai_local_queue_v1).toEqual(fits);

    // A subsequent 400 KiB spool write cannot encroach into the 256 KiB safety buffer.
    const spool = new EventSpool(chromeLocalStorageAdapter());
    const tiny = {
      kind: 'content_note', provenance: { source_id: 'tight' }, content: { text: 'y'.repeat(400 * KiB) },
      context: { capture_seq: 1 },
    } as BrowserRawEvent;
    await expect(spool.enqueue(tiny)).rejects.toThrow('Shared offline storage');
    expect(await getBytesInUse(null)).toBeLessThanOrEqual(10 * MiB - 256 * KiB);

    // Shrinking/clearing a key always remains possible even when over budget.
    db.extra = 'z'.repeat(512 * KiB);
    await storeQueue('raw_ai_local_queue_v1', [], 2);
    expect(db.raw_ai_local_queue_v1).toEqual([]);
  });
});
