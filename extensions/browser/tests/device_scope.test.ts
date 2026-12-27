import { afterEach, expect, it, vi } from 'vitest';
import { postBatchToHub, revokeEventFromHub } from '../src/background';
import { buildActiveClipEvent, buildExcerptEvent } from '../src/content';
import { feedProfiles, type FeedRecipe } from '../src/feed_recipe';
import { mayDeliver } from '../src/observations';
import { buildActivity } from '../src/page_evidence';
import { recordTabSourceId, releaseTabSourceId } from '../src/revocation';
import { EventSpool, type KeyValueStorage } from '../src/spool';
import { DEFAULT_SETTINGS, type BrowserRawEvent } from '../src/types';

const settings = { ...DEFAULT_SETTINGS, ownerToken: 'test-only', recordActivity: true };
const desktop = { tier: 'shareable', device_bound: true, locked: true } as const;
const restricted = { tier: 'local_only', locked: true } as const;
const url = 'https://public.example/page';
const visit = 'a'.repeat(32);
const activity = (seq = 1) => buildActivity({
  visit, seq, url, at: 10_000 + seq, action: 'scroll', dwell: 800, depth: 0.3, scrollable: true,
});
function storage(): KeyValueStorage {
  const db = new Map<string, unknown>();
  return {
    async get(key) { return structuredClone(db.get(key)); },
    async set(key, value) { db.set(key, structuredClone(value)); },
  };
}
const profile: FeedRecipe = {
  schema: 1, name: 'fixture', hosts: ['stream.example'], routes: ['/home', '/post/:id'],
  exclude: ['private'], root: 'main', card: 'article', text: '.text', author: '.author',
  permalink: '/post/:id', controls: {},
};
const post = (init?: RequestInit): BrowserRawEvent[] => JSON.parse(String(init?.body)).events;

function gate() {
  let open!: () => void;
  const pending = new Promise<void>(resolve => { open = resolve; });
  return { pending, open };
}

function pendingClip() {
  return buildActiveClipEvent({
    url, title: 'Synthetic page', sessionKey: visit, text: 'First action', capturedAt: 1234,
    dwellMs: 1800, scrollDepth: 0.25,
  });
}
afterEach(() => {
  if (feedProfiles.at(-1) === profile) feedProfiles.pop();
});

it('scopes feed clips before spooling and never admits full feeds, excluded paths or an unbounded clip', async () => {
  feedProfiles.push(profile);
  const common = { url: 'https://stream.example/home', title: 'Fixture', sessionKey: visit, dwellMs: 1200, scrollDepth: 0.25 };
  const passive = buildExcerptEvent({
    ...common, attention: 0.4, excerpt: { text: 'A selected sentence', kind: 'selection', captured_at: 1234 },
  });
  const params = { ...common, text: 'A second sentence', capturedAt: 1235 };
  const manual = buildActiveClipEvent({ ...params, privacyTier: 'shareable' });
  const old = buildActiveClipEvent({ ...params, privacyTier: 'local_only' });
  expect(old.privacy).toEqual({ tier: 'local_only' });
  expect(mayDeliver(old, settings)).toBe(true);
  const backing = storage();
  await new EventSpool(backing).enqueueMany([passive, manual]);
  expect((await new EventSpool(backing).list()).map(event => event.privacy)).toEqual([desktop, desktop]);
  for (const event of [passive, manual]) {
    expect(mayDeliver(event, settings)).toBe(true);
    expect(mayDeliver({ ...event, privacy: { tier: 'shareable' } }, settings)).toBe(false);
    expect(mayDeliver({ ...event, kind: 'page_read' }, settings)).toBe(false);
    expect(mayDeliver({ ...event, kind: 'page_pin' }, settings)).toBe(false);
    expect(mayDeliver(event, { ...settings, trackFeed: false })).toBe(false);
    expect(mayDeliver(event, { ...settings, blockedDomains: ['stream.example'] })).toBe(false);
  }
  const privateClip = buildActiveClipEvent({ ...params, url: 'https://stream.example/private' });
  expect(mayDeliver(privateClip, settings)).toBe(false);
});

it.each([
  ['{}', 200], ['<html>legacy</html>', 200], ['{"device_bound_supported":false}', 200],
  ['{"device_bound_supported":"true"}', 200], ['{"device_bound_supported":true}', 401],
] as const)('sends only a restricted copy on an unsupported response %s (%i)', async (body, status) => {
  const event = activity();
  event.privacy!.pii_tags = ['fixture'];
  const legacy = { ...activity(2), privacy: { tier: 'local_only' } } as const;
  const events = [event, legacy];
  const copy = structuredClone(events);
  const send = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) =>
    init?.method === 'GET' ? new Response(body, { status }) : Response.json({ created: 2 }));
  const result = await postBatchToHub(settings, events, send, new EventSpool(storage()));
  expect(result.ok).toBe(true);
  expect(send).toHaveBeenCalledTimes(2);
  const [[endpoint, probe], [, write]] = send.mock.calls;
  expect(endpoint).toBe(settings.hubUrl + '/api/v2/health');
  expect(probe).toMatchObject({ method: 'GET', credentials: 'omit', redirect: 'error', cache: 'no-store' });
  expect(probe?.headers).toBeUndefined();
  expect(probe?.body).toBeUndefined();
  expect(post(write).map(e => e.privacy)).toEqual([{ ...restricted, pii_tags: ['fixture'] }, legacy.privacy]);
  expect(events).toEqual(copy);
});

it.each([true, false])('probes both destinations independently when the first supports device scope = %s', async capable => {
  const writes: BrowserRawEvent[] = [];
  const send = vi.fn(async (target: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === 'GET') return Response.json({ device_bound_supported: String(target).includes(':8765') === capable });
    writes.push(...post(init));
    if (writes.length === 1) throw new TypeError('offline');
    return Response.json({ created: 1 });
  });
  const result = await postBatchToHub(settings, [activity()], send, 'retry');
  expect(result).toMatchObject({ ok: true, activeHubUrl: 'http://127.0.0.1:8741' });
  expect(send.mock.calls.map(([target]) => target)).toEqual([8765, 8741].flatMap(port =>
    ['/health', '/events/batch'].map(path => 'http://127.0.0.1:' + port + '/api/v2' + path)));
  expect(writes.map(e => e.privacy)).toEqual(capable ? [desktop, restricted] : [restricted, desktop]);
});

it('retains new scope across an offline restart and never upgrades old items or revisions with the same ID', async () => {
  const backing = storage();
  const spool = new EventSpool(backing);
  const legacy = { ...activity(), privacy: { tier: 'local_only' } } as const;
  await spool.enqueueMany([legacy, activity(2)]);
  const revised = activity();
  revised.context.capture_seq = 3;
  const writes: BrowserRawEvent[] = [];
  const send = async (_target: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === 'GET') return Response.json({ device_bound_supported: true });
    const batch = post(init);
    writes.push(...batch);
    return Response.json({ updated: batch.length });
  };
  await postBatchToHub(settings, [revised], send, spool);
  expect(writes[0].privacy).toEqual(legacy.privacy);
  expect(revised.privacy).toEqual(desktop);
  await spool.enqueue(revised);
  const offline = vi.fn(async () => { throw new TypeError('offline'); });
  await spool.flush(async batch => (await postBatchToHub(settings, batch, offline, 'retry')).ok);
  expect(offline).toHaveBeenCalledTimes(2);
  const restart = new EventSpool(backing);
  expect((await restart.list()).map(e => e.privacy)).toEqual([desktop, legacy.privacy]);
  expect(await restart.flush(async batch => (await postBatchToHub(settings, batch, send, 'retry')).ok))
    .toEqual({ sent: 2, remaining: 0 });
  expect(writes.slice(1).map(e => e.privacy)).toEqual([desktop, legacy.privacy]);
});

it.each([{ enabled: false }, { blockedDomains: ['public.example'] }, { recordActivity: false }, { hubUrl: 'http://127.0.0.1:8833' }])(
  'respects a policy change during preflight %o', async change => {
    const send = vi.fn(async () => Response.json({ device_bound_supported: true }));
    const read = async () => ({ ...settings, ...change });
    const result = await postBatchToHub(settings, [activity()], send, 'retry', read);
    expect(result).toMatchObject({ ok: false, rejected: true, status: 'disabled' });
    expect(send).toHaveBeenCalledTimes(1);
    expect(send).toHaveBeenCalledWith(settings.hubUrl + '/api/v2/health', expect.objectContaining({ method: 'GET' }));
  },
);

it('remembers the original destination of a queued clip without falling back after a denial', async () => {
  const calls: string[] = [];
  const workbench = 'http://127.0.0.1:8765';
  const other = 'http://127.0.0.1:8741';
  const clip = pendingClip();
  const session = new Map<string, unknown>();
  vi.stubGlobal('chrome', { storage: { session: {
    get: async (k: string) => ({ [k]: session.get(k) }),
    set: async (patch: Record<string, unknown>) => { for (const [k,v] of Object.entries(patch)) session.set(k, v); },
    remove: async (key: string) => { session.delete(key); },
  } } });
  const options = { ...settings, hubUrl: workbench, ownerToken: '' };
  const send = async (target: RequestInfo | URL) => {
    const origin = new URL(String(target)).origin;
    calls.push(origin);
    return origin === other ? Response.json({ deleted: true }) : new Response(null, { status: 403 });
  };
  const withdraw = (hubUrl: string, activeHubUrl?: string) => revokeEventFromHub({
    settings: { ...settings, hubUrl, ownerToken: '' }, spool: new EventSpool(storage()),
    sourceId: clip.provenance.source_id, fetchFn: send, activeHubUrl,
  });
  try {
    await recordTabSourceId(clip, { tab: { id: 18 } } as chrome.runtime.MessageSender, 'https://public.example');
    const retry = await postBatchToHub(options, [clip], async target => {
      if (String(target).startsWith(workbench)) throw new Error('offline');
      return String(target).endsWith('/health') ? Response.json({}) : Response.json({ created: 1 });
    }, 'retry');
    expect(retry).toMatchObject({ ok: true, activeHubUrl: other });
    expect(await withdraw(workbench)).toMatchObject({ revokedOnHub: true, activeHubUrl: other });
    expect(calls.splice(0)).toEqual([other]);
    const explicit = 'http://127.0.0.1:28701';
    expect(await withdraw(explicit)).toMatchObject({ ok: false, error: 'permission_denied' });
    expect(calls.splice(0)).toEqual([explicit]);
    await releaseTabSourceId(18);
    expect(await withdraw(workbench)).toMatchObject({ ok: false, error: 'permission_denied' });
    expect(calls).toEqual([workbench]);
  } finally {
    vi.unstubAllGlobals();
  }
});

it('cancels a same-ID direct write still probing when the previous offline copy is withdrawn', async () => {
  const spool = new EventSpool(storage());
  const clip = pendingClip();
  const sourceId = clip.provenance.source_id;
  const entered = gate(), release = gate();
  const writes: string[] = [];
  await spool.enqueue({ ...clip, privacy: { tier: 'local_only' } });
  const send = async (target: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === 'GET') {
      entered.open();
      await release.pending;
      return Response.json({ device_bound_supported: true });
    }
    writes.push(String(target));
    return Response.json({ created: 1 });
  };
  const direct = postBatchToHub(settings, [clip], send, spool);
  await entered.pending;
  const undo = revokeEventFromHub({ settings, sourceId, spool, fetchFn: async () => Response.json({ deleted: false }) });
  await new Promise(resolve => setTimeout(resolve, 0));
  release.open();
  expect(await undo).toMatchObject({ ok: true, removedFromSpool: true, revokedOnHub: false });
  expect(await direct).toMatchObject({ ok: false, rejected: true, status: 'withdrawn' });
  expect(await postBatchToHub(settings, [clip], send, spool)).toMatchObject({ rejected: true, status: 'withdrawn' });
  expect(await spool.enqueueWithReceipt([clip], true)).toEqual({ queued: 0, retained: 0 });
  expect(writes).toEqual([]);
  expect(await spool.list()).toEqual([]);
});

it.each(['direct', 'retry'] as const)('orders undo behind a %s POST and never confirms a missing delete receipt', async path => {
  for (const lost of [false, true]) {
    const spool = new EventSpool(storage());
    const clip = pendingClip();
    const sourceId = clip.provenance.source_id;
    const entered = gate(), release = gate();
    const sequence: string[] = [];
    const endpoint = { ...settings, hubUrl: 'http://127.0.0.1:8742' };
    const send = async (target: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === 'GET') return Response.json({ device_bound_supported: true });
      if (String(target).endsWith('/revoke')) {
        sequence.push('revoke');
        return Response.json({ deleted: !lost });
      }
      entered.open();
      await release.pending;
      sequence.push('write');
      if (lost) throw new TypeError('acknowledgement lost');
      return Response.json({ created: 1 });
    };
    await spool.enqueue(clip);
    const write = path === 'direct'
      ? postBatchToHub(endpoint, [clip], send, spool)
      : spool.flush(async batch => {
        const result = await postBatchToHub(endpoint, batch, send, 'retry');
        return result.ok || 'unconfirmed';
      });
    await entered.pending;
    const undo = revokeEventFromHub({ settings: endpoint, sourceId, spool, fetchFn: send });
    await new Promise(resolve => setTimeout(resolve, 0));
    const before = sequence.slice();
    release.open();
    const result = await write;
    expect(await undo).toMatchObject({ ok: !lost, deleted: !lost, revokedOnHub: !lost });
    expect(before).toEqual([]);
    expect(sequence).toEqual(['write', 'revoke']);
    if (path === 'direct') expect(result).toMatchObject({ rejected: true, status: 'withdrawn' });
    expect(await spool.list()).toEqual([]);
  }
});
