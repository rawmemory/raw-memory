import { afterEach, describe, expect, it, vi } from 'vitest';
import { focusedTab, matchesSender, postBatchToHub } from '../src/background';
import {
  attributeTab,
  buildActivity,
  captureContext,
  controlKind,
  newVisitId,
  pageRef,
  scrollProgress,
} from '../src/page_evidence';
import { mayDeliver } from '../src/observations';
import { canonicalizeUrl } from '../src/sanitizer';
import { EventSpool, type KeyValueStorage } from '../src/spool';
import { DEFAULT_SETTINGS, type BrowserRawEvent, type PageAction } from '../src/types';

const PAGE = 'https://docs.example.test/guide?q=public';
const VISIT = 'a'.repeat(32);
const TAB = { id: 11, windowId: 7, active: true, incognito: false, url: PAGE } as chrome.tabs.Tab;
const SENDER: chrome.runtime.MessageSender = { frameId: 0, tab: TAB, url: PAGE };

function action(seq = 1, type: PageAction = 'button_click') {
  return buildActivity({
    visit: VISIT, seq, url: PAGE, at: 10_000 + seq, action: type, dwell: 1550.6, depth: 0.25, scrollable: true,
  });
}

function page(seq: number): BrowserRawEvent {
  const url = canonicalizeUrl(PAGE);
  return {
    source: 'browser', kind: 'page_read', actor: 'self', t_start: 1, t_end: 100 + seq,
    content: { url, url_norm: url, title: 'Synthetic page', text: 'Revision ' + seq },
    context: {
      ...captureContext(PAGE, VISIT, seq), content_source: 'dom',
      curation_tier: 'raw', word_count: 2, dwell_ms: 99 + seq, scroll_depth: 0,
    },
    provenance: { connector: 'browser-mv3', source_id: 'mv3:' + VISIT, locator: url },
  };
}

afterEach(() => {
  vi.unstubAllGlobals();
  document.body.replaceChildren();
});

describe('visit, page and tab attribution', () => {
  it('uses fresh visits even for identical documents and stable references within a visit', () => {
    const first = newVisitId();
    expect(first).toMatch(/^[0-9a-f]{32}$/);
    expect(newVisitId()).not.toBe(first);
    expect(captureContext(PAGE, first, 7)).toEqual({
      capture_method: 'mv3', engine: 'chromium', visit_id: first, capture_seq: 7,
      page_ref: pageRef(PAGE), duration_source: 'foreground',
    });
  });

  it('distinguishes origins, document queries and hash routes, ignoring headings, trackers and credentials', () => {
    const ref = pageRef(PAGE);
    expect(ref).toMatch(/^[0-9a-f]{16}$/);
    expect(pageRef(PAGE + '&token=omitted&utm_source=ignored#chapter')).toBe(ref);
    expect(pageRef(PAGE + '#appendix')).toBe(ref);
    expect(pageRef(PAGE.replace('https:', 'http:'))).not.toBe(ref);
    expect(pageRef(PAGE.replace('docs.', 'www.docs.'))).not.toBe(ref);
    expect(pageRef(PAGE + '&page=2')).not.toBe(ref);
    const route = pageRef(PAGE + '#/project/1?tab=notes');
    expect(route).not.toBe(ref);
    expect(pageRef(PAGE + '#!/project/1?token=omitted&tab=notes')).toBe(route);
    expect(pageRef(PAGE + '#/project/2?tab=notes')).not.toBe(route);
    expect(pageRef(PAGE + '#/project/1?tab=tasks')).not.toBe(route);
  });

  it('serializes concurrent install/run initialization and retains only opaque tab/window/document references', async () => {
    function area() {
      return { get: vi.fn(async () => ({})), set: vi.fn(async () => {}) };
    }
    const storage = { local: area(), session: area() };
    vi.stubGlobal('chrome', { storage });
    vi.stubGlobal('navigator', { userAgentData: { brands: [{ brand: 'Chromium' }, { brand: 'Google Chrome' }] } });
    const [first, second, other] = [action(1), action(2), action(3)];
    await Promise.all([
      attributeTab(first, TAB, 'document-A'),
      attributeTab(second, TAB, 'document-A'),
      attributeTab(other, { ...TAB, id: 12 }, 'document-B', 'ego-lite'),
    ]);
    expect(storage.local.set).toHaveBeenCalledTimes(1);
    expect(storage.session.set).toHaveBeenCalledTimes(1);
    expect(first.context.browser).toBeUndefined();
    expect(other.context.browser).toBe('ego-lite');
    expect(other.context.browser_source).toBe('user_label');
    for (const key of ['profile_ref', 'window_ref', 'tab_ref', 'document_ref'] as const) {
      expect(first.context[key]).toMatch(/^[0-9a-f]{16}$/);
      expect(first.context[key]).toBe(second.context[key]);
    }
    expect(other.context.window_ref).toBe(first.context.window_ref);
    expect(other.context.tab_ref).not.toBe(first.context.tab_ref);
    expect(other.context.document_ref).not.toBe(first.context.document_ref);
    expect(JSON.stringify(first)).not.toContain('document-A');
  });

  it('does not invent profile/run identity or browser from malformed storage and compatibility UA', async () => {
    vi.resetModules();
    const fresh = await import('../src/page_evidence');
    const set = vi.fn();
    vi.stubGlobal('chrome', {
      storage: {
        local: { get: async (key: string) => ({ [key]: 'malformed' }), set },
        session: { get: async () => { throw new Error('unavailable'); }, set },
      },
    });
    vi.stubGlobal('navigator', { userAgent: 'Chrome/100', userAgentData: { brands: [{ brand: 'Chromium' }] } });
    const event = action();
    await fresh.attributeTab(event, TAB, 'doc');
    expect(set).not.toHaveBeenCalled();
    for (const key of ['profile_ref', 'window_ref', 'tab_ref', 'document_ref', 'browser']) {
      expect(event.context).not.toHaveProperty(key);
    }
  });
});

describe('observed actions', () => {
  it('never reports a full scroll for a short page, invalid geometry or overscroll at the top', () => {
    expect(scrollProgress(500, 500, 0)).toBeNull();
    expect(scrollProgress(600, 500, 0)).toBeNull();
    expect(scrollProgress(0, 100, 12)).toBeNull();
    expect(scrollProgress(100, 500, NaN)).toBeNull();
    expect(scrollProgress(100, Infinity, 500)).toBeNull();
    expect(scrollProgress(200, 600, -10)).toBe(0);
    expect(scrollProgress(200, 600, 100)).toBe(0.25);
    expect(scrollProgress(200, 600, 700)).toBe(1);
  });

  it('classifies the nearest enabled control without retaining text or destinations', () => {
    document.body.innerHTML = `
      <a href="/omitted"><span>Link</span></a>
      <button><svg><path/></svg></button><summary>Toggle</summary><div role="tab">Tab</div>
      <button disabled>Disabled</button><div role="button" aria-disabled="true">Disabled</div><input value="omitted">`;
    const kind = (s: string) => controlKind(document.querySelector(s)!);
    expect(kind('span')).toBe('link_click');
    expect(kind('path')).toBe('button_click');
    expect(kind('summary')).toBe('control_click');
    expect(kind('[role=tab]')).toBe('control_click');
    for (const selector of ['button:disabled', '[aria-disabled]', 'input', 'body']) expect(kind(selector)).toBeNull();
  });

  it.each([
    ['button_click', 'trusted_event'], ['link_click', 'trusted_event'], ['control_click', 'trusted_event'],
    ['submit', 'trusted_event'], ['scroll', 'viewport'], ['foreground', 'focus_gate'],
  ] as const)('attributes %s to its visit and omits the query and all text', (kind, source) => {
    const event = action(5, kind);
    const url = PAGE.split('?')[0];
    expect(event).toMatchObject({
      kind: 'page_activity', t_start: 10005, t_end: 10005, privacy: { tier: 'shareable', device_bound: true, locked: true },
      context: {
        parent_source_id: 'mv3:' + VISIT, action: kind, action_source: source, content_source: 'none',
        capture_seq: 5, page_ref: pageRef(PAGE), dwell_ms: 1551, scroll_depth: 0.25, scrollable: true,
      },
      provenance: { source_id: 'mv3:' + VISIT + '#act-5', locator: url, connector: 'browser-mv3' },
    });
    expect(event.content).toEqual({ title: '', url, url_norm: url, text: '' });
    expect(JSON.stringify(event)).not.toContain('q=public');
  });
});

describe('worker tab and sender verification', () => {
  it('requires the active non-private tab in a known focused window', () => {
    expect(focusedTab(TAB, 7)).toBe(true);
    expect(focusedTab(TAB, 8)).toBe(false);
    expect(focusedTab(TAB, null)).toBe(false);
    expect(focusedTab(undefined, 7)).toBe(false);
    expect(focusedTab({ ...TAB, active: false }, 7)).toBe(false);
    expect(focusedTab({ ...TAB, incognito: true }, 7)).toBe(false);
  });

  it('accepts same-document route changes only when the active document and current tab agree', () => {
    const sender = { ...SENDER, url: PAGE + '#/previous', documentId: 'doc', documentLifecycle: 'active' as const };
    expect(matchesSender(page(1), sender)).toBe(true);
    expect(matchesSender(page(1), { ...sender, url: 'https://other.example.org/' })).toBe(false);
    expect(matchesSender(page(1), { ...sender, documentId: undefined })).toBe(false);
  });

  it('requires a top-level sender, a current route and consistent URL attribution', () => {
    for (const event of [page(1), action()]) {
      expect(matchesSender(event, SENDER)).toBe(true);
      expect(matchesSender(event, { ...SENDER, url: PAGE + '#paragraph' })).toBe(true);
      for (const mismatch of [
        { tab: undefined }, { tab: { ...TAB, incognito: true } }, { frameId: 4 }, { frameId: undefined },
        { tab: { ...TAB, url: PAGE + '#/next' } }, { url: 'about:blank' }, { url: PAGE + '&q=next' },
        { url: undefined }, { documentLifecycle: 'prerender' as const },
      ]) {
        expect(matchesSender(event, { ...SENDER, ...mismatch })).toBe(false);
      }
      const wrong = 'https://other.example.test/';
      for (const field of ['url', 'url_norm'] as const) {
        expect(matchesSender({ ...event, content: { ...event.content, [field]: wrong } }, SENDER)).toBe(false);
      }
      expect(matchesSender({ ...event, provenance: { ...event.provenance, locator: wrong } }, SENDER)).toBe(false);
      expect(matchesSender({ ...event, context: { ...event.context, page_ref: 'stale' } }, SENDER)).toBe(false);
    }
    expect(matchesSender({} as BrowserRawEvent, SENDER)).toBe(false);
  });
});

describe('Hub delivery confirmation', () => {
  it.each([302, 400, 401, 403, 409, 422, 429, 500, 503])(
    'never changes endpoint after HTTP %i',
    async (status) => {
      const send = vi.fn(async () => new Response(null, { status }));
      const result = await postBatchToHub(DEFAULT_SETTINGS, [page(1)], send);
      expect(result).toMatchObject({ ok: false, status: 'http_' + status });
      expect(send).toHaveBeenCalledTimes(1);
      expect(send).toHaveBeenCalledWith(DEFAULT_SETTINGS.hubUrl + '/api/v2/events/batch', expect.objectContaining({
        redirect: 'manual', method: 'POST',
      }));
    },
  );

  it.each([
    '', '<html>OK</html>', '{}', '{"ok":true}', '{"created":"1"}', '{"updated":-1,"created":2}',
    '{"created":2}', '{"created":0.5,"updated":0.5}', '{"ok":false,"created":1}', '{"error":"failure","created":1}',
  ])('keeps the event unconfirmed after a misleading 200 body %s', async (body) => {
    const send = vi.fn(async () => new Response(body));
    const result = await postBatchToHub(DEFAULT_SETTINGS, [page(1)], send);
    expect(result).toMatchObject({ ok: false, status: 'unconfirmed' });
    expect(result.rejected).not.toBe(true);
    expect(send).toHaveBeenCalledTimes(1);
  });

  it('distinguishes deleted skips from success and transient errors, including a mixed batch', async () => {
    for (const events of [[action(1)], [action(1), action(2)]]) {
      const send = vi.fn(async () => new Response(JSON.stringify({ existing: events.length - 1, deleted_skipped: 1 })))
        .mockResolvedValueOnce(Response.json({ device_bound_supported: true }));
      const result = await postBatchToHub(DEFAULT_SETTINGS, events, send);
      expect(result).toMatchObject({ ok: false, status: 'deleted_skipped', rejected: true });
      expect(send).toHaveBeenCalledTimes(2);
      expect(send).toHaveBeenNthCalledWith(1, DEFAULT_SETTINGS.hubUrl + '/api/v2/health', expect.objectContaining({ method: 'GET' }));
    }
  });

  it('only retries unreachable default endpoints and never sends events to non-loopback URLs', async () => {
    const send = vi.fn(async () => new Response('{"updated":1,"existing":1}'))
      .mockRejectedValueOnce(new TypeError('offline'))
      .mockResolvedValueOnce(Response.json({ device_bound_supported: true }));
    const result = await postBatchToHub(DEFAULT_SETTINGS, [action(1), action(2)], send);
    expect(result).toMatchObject({ ok: true, status: 'updated', activeHubUrl: 'http://127.0.0.1:8741' });
    expect(send).toHaveBeenCalledTimes(3);
    expect(send).toHaveBeenNthCalledWith(2, 'http://127.0.0.1:8741/api/v2/health', expect.objectContaining({ method: 'GET' }));
    expect(send).toHaveBeenNthCalledWith(3, 'http://127.0.0.1:8741/api/v2/events/batch', expect.objectContaining({ method: 'POST' }));
    const rejected = await postBatchToHub({ ...DEFAULT_SETTINGS, hubUrl: PAGE }, [action(1)], send);
    expect(rejected).toMatchObject({ ok: false, rejected: true, status: 'invalid_endpoint' });
    expect(send).toHaveBeenCalledTimes(3);
  });
});

function storage(): KeyValueStorage {
  const store = new Map<string, unknown>();
  return {
    async get(key) { return structuredClone(store.get(key)); },
    async set(key, value) { store.set(key, structuredClone(value)); },
  };
}

describe('durable event spool under concurrency', () => {
  it('serializes simultaneous writers and counts genuine evictions rather than duplicate revisions', async () => {
    const spool = new EventSpool(storage(), 4);
    await Promise.all([1, 2, 3, 4].map((n) => spool.enqueue(action(n))));
    expect(await spool.list()).toEqual([action(1), action(2), action(3), action(4)]);
    await Promise.all([spool.enqueue(page(3)), spool.enqueue(page(1)), spool.enqueue(page(2)), spool.enqueue(page(3))]);
    expect(await spool.list()).toEqual([action(2), action(3), action(4), page(3)]);
    expect(await spool.lost()).toBe(1);
  });

  it('isolates a denied event and retires a tombstone without losing later visits', async () => {
    const spool = new EventSpool(storage());
    for (const n of [1, 2, 3, 4]) await spool.enqueue(action(n));
    const result = await spool.flush(async batch => {
      if (batch.some(ev => ev.context.capture_seq === 2)) return 'rejected';
      if (batch.some(ev => ev.context.capture_seq === 3)) return 'deleted';
      return true;
    });
    expect(result).toEqual({ sent: 2, remaining: 1 });
    expect(await spool.list()).toEqual([action(2)]);
    expect(await spool.lost()).toBe(0);
  });

  it('keeps explicit captures ahead of bulk observations and counts bytes as well as records', async () => {
    const spool = new EventSpool(storage(), 3, 8000);
    const view = (n: number) => ({ ...action(n), kind: 'feed_view' as const });
    await spool.enqueueMany([page(1), view(2), view(3), view(4)]);
    expect(await spool.list()).toEqual([page(1), view(3), view(4)]);
    const tooLarge = view(5);
    tooLarge.content.text = '水'.repeat(3000);
    await spool.enqueue(tooLarge);
    expect(await spool.list()).toEqual([page(1), view(3), view(4)]);
    expect(await spool.lost()).toBe(2);
  });

  it('bounds requests against a rejecting Hub and keeps unsupported observations for retry', async () => {
    const spool = new EventSpool(storage());
    await spool.enqueueMany(Array.from({ length: 100 }, (_, i) => action(i + 1)));
    const reject = vi.fn(async () => 'rejected' as const);
    expect(await spool.flush(reject)).toEqual({ sent: 0, remaining: 100 });
    expect(reject.mock.calls.length).toBeLessThanOrEqual(12);
    expect(await spool.lost()).toBe(0);
  });

  it('combines overlapping flushes and acknowledges only a delivered revision', async () => {
    const spool = new EventSpool(storage());
    await Promise.all([spool.enqueue(page(1)), spool.enqueue(action(2)), spool.enqueue(action(3))]);
    const send = vi.fn(async (batch: BrowserRawEvent[]) => {
      expect(batch).toEqual([page(1)]);
      await Promise.all([
        spool.enqueue(page(5)),
        spool.enqueue(action(4)),
        spool.removeBySourceId(action(2).provenance.source_id),
        spool.removeBySourceId(action(3).provenance.source_id),
      ]);
      return true;
    });
    const results = await Promise.all([spool.flush(send, 1), spool.flush(send, 1)]);
    expect(send).toHaveBeenCalledTimes(1);
    expect(results).toEqual([{ sent: 1, remaining: 2 }, { sent: 1, remaining: 2 }]);
    expect(await spool.list()).toEqual([page(5), action(4)]);
    await spool.enqueue(page(1));
    expect(await spool.list()).toEqual([page(5), action(4)]);
  });

  it('never restores revoked entries after a failed request or overwrites a new revision', async () => {
    const spool = new EventSpool(storage());
    await Promise.all([spool.enqueue(action(1)), spool.enqueue(page(2))]);
    const failure = await spool.flush(async () => {
      await spool.removeBySourceId(action(1).provenance.source_id);
      await spool.enqueue(page(3));
      return false;
    });
    expect(failure).toEqual({ sent: 0, remaining: 1 });
    expect(await spool.list()).toEqual([page(3)]);
    expect(await spool.flush(async () => true)).toEqual({ sent: 1, remaining: 0 });
  });

  it('rechecks preview policy offline and never downgrades the full revision on a late retry', async () => {
    const preview = page(1);
    Object.assign(preview.context, {
      capture_stage: 'preview', truncated: true, format: 'plain_text', dwell_ms: 10_000,
    });
    const full = page(2);
    full.context.dwell_ms = 30_000;
    const disabled = { ...DEFAULT_SETTINGS, trackReading: false };
    expect(mayDeliver(preview, DEFAULT_SETTINGS)).toBe(true);
    expect(mayDeliver(preview, disabled)).toBe(false);
    expect(mayDeliver(preview, { ...DEFAULT_SETTINGS, minDwellMs: 45_000 })).toBe(false);
    expect(mayDeliver(preview, { ...DEFAULT_SETTINGS, blockedDomains: ['docs.example.test'] })).toBe(false);
    const inbox = { ...preview, content: { ...preview.content, url: 'https://docs.example.test/inbox' } };
    expect(mayDeliver(inbox, DEFAULT_SETTINGS)).toBe(false);

    const spool = new EventSpool(storage());
    const send = vi.fn(async () => true);
    const flush = () => spool.flush(send, 25, ev => mayDeliver(ev, disabled));
    await spool.enqueue(preview);
    expect(await flush()).toEqual({ sent: 0, remaining: 1 });
    expect(send).not.toHaveBeenCalled();
    await spool.enqueue(full);
    await spool.enqueue(preview);
    expect(await flush()).toEqual({ sent: 1, remaining: 0 });
    expect(send).toHaveBeenCalledWith([full]);
  });

  it('keeps ineligible events queued and rechecks policy between batches', async () => {
    const spool = new EventSpool(storage());
    await Promise.all([spool.enqueue(action(1)), spool.enqueue(page(2)), spool.enqueue(action(3))]);
    let enabled = true;
    const eligible = (event: BrowserRawEvent) => enabled && event.kind === 'page_activity';
    const send = vi.fn(async () => { enabled = false; return true; });
    expect(await spool.flush(send, 1, eligible)).toEqual({ sent: 1, remaining: 2 });
    expect(send).toHaveBeenCalledTimes(1);
    expect(await spool.list()).toEqual([page(2), action(3)]);
    expect(await spool.flush(send, 1, eligible)).toEqual({ sent: 0, remaining: 2 });
    expect(send).toHaveBeenCalledTimes(1);
    expect(await spool.lost()).toBe(0);
  });
});

it('makes progress behind rejected events after the service worker restarts, without retry storms', async () => {
  const backing = storage();
  const spool = new EventSpool(backing);
  await spool.enqueueMany(Array.from({ length: 25 }, (_, i) => action(i + 1)));
  let sent = 0;
  for (let i = 0; i < 4; i++) {
    const attempt = vi.fn(async (batch: BrowserRawEvent[]) =>
      batch.some(ev => ev.context.capture_seq! < 12) ? 'rejected' as const : true);
    sent += (await new EventSpool(backing).flush(attempt)).sent;
    expect(attempt.mock.calls.length).toBeLessThanOrEqual(18);
  }
  expect(sent).toBe(14);
  expect(await spool.lost()).toBe(0);
});

it('splits a payload-too-large response without discarding smaller peers', async () => {
  const result = await postBatchToHub(DEFAULT_SETTINGS, [action(1), action(2)],
    async () => new Response(null, { status: 413 }));
  expect(result).toMatchObject({ ok: false, rejected: true, status: 'http_413' });
});

it('retains that a write needs a remote delete receipt across worker restarts', async () => {
  const backing = storage();
  const ev = action(1);
  await new EventSpool(backing).enqueueWithReceipt([ev], true);
  expect(await new EventSpool(backing).withdraw(ev.provenance.source_id))
    .toEqual({ removed: true, needsReceipt: true });
  await new EventSpool(backing).enqueue(ev);
  expect(await new EventSpool(backing).withdraw(ev.provenance.source_id))
    .toEqual({ removed: true, needsReceipt: false });
});

it('keeps an unconfirmed replay local to the queue and requires a real receipt for later undo', async () => {
  const backing = storage();
  const spool = new EventSpool(backing);
  const ev = action(1);
  await spool.enqueue(ev);
  await spool.flush(async () => 'unconfirmed');
  expect(await spool.list()).toEqual([ev]);
  await new EventSpool(backing).flush(async batch => {
    expect(batch).toEqual([ev]);
    return false;
  });
  expect((await spool.withdraw(ev.provenance.source_id)).needsReceipt).toBe(true);
});

it('does not silently replace an unreadable queue when a new event arrives', async () => {
  const backing = storage();
  const key = 'context_hub_event_spool_v1';
  await backing.set(key, { damaged: true });
  await expect(new EventSpool(backing).enqueue(action(1))).rejects.toThrow('Unreadable offline queue');
  expect(await backing.get(key)).toEqual({ damaged: true });
});
