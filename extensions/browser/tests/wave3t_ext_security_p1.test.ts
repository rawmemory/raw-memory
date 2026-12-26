import { afterEach, describe, expect, it, vi } from 'vitest';
import { context, metadataOrigin, targets } from '../src/ai_metadata_dom';
import { projectTimes } from '../src/ai_metadata_react';
import { monitorAiPage } from '../src/ai_observer';
import { fillFieldsInDocument } from '../src/blind_fill';
import { EventSpool, type KeyValueStorage } from '../src/spool';
import { DEFAULT_SETTINGS, type BrowserRawEvent } from '../src/types';

// The extension's tsconfig intentionally excludes Node/jsdom globals.
const { readFileSync } = await vi.importActual<{
  readFileSync(path: string, encoding: 'utf8'): string;
}>('node:fs');
const { JSDOM } = await vi.importActual<{
  JSDOM: new (html: string, opts?: { url?: string }) => { window: Window & { document: Document } };
}>('jsdom');

function memoryStorage(): KeyValueStorage {
  const map = new Map<string, unknown>();
  return {
    async get(key) {
      return structuredClone(map.get(key));
    },
    async set(key, value) {
      map.set(key, structuredClone(value));
    },
  };
}

type OnMessageListener = (
  msg: Record<string, unknown>,
  sender: chrome.runtime.MessageSender,
  sendResponse: (res: unknown) => void,
) => boolean | void;

async function setupBackgroundEnv(initialSettings: Record<string, unknown> = {}) {
  vi.resetModules();
  const localStore: Record<string, unknown> = {
    context_hub_settings_v1: { ...DEFAULT_SETTINGS, ...initialSettings },
  };
  const sessionStore: Record<string, unknown> = {};
  const onMessageListeners: OnMessageListener[] = [];
  const onRemovedListeners: Array<(tabId: number) => void> = [];
  const tabsGet = vi.fn();
  const tabsSendMessage = vi.fn(async (): Promise<Record<string, unknown>> => ({
    filledFields: ['password'],
    skippedFields: [],
  }));
  const tabsCreate = vi.fn(async () => ({}));
  const tabsQuery = vi.fn(async () => [] as Array<Partial<chrome.tabs.Tab>>);
  const badgeText = vi.fn(async () => {});
  const badgeColor = vi.fn(async () => {});

  vi.stubGlobal('chrome', {
    runtime: {
      id: 'test-ext-id',
      lastError: undefined,
      getURL: (p: string) => `chrome-extension://test-ext-id/${p}`,
      onInstalled: { addListener: vi.fn() },
      onStartup: { addListener: vi.fn() },
      onMessage: { addListener: (fn: OnMessageListener) => onMessageListeners.push(fn) },
    },
    storage: {
      local: {
        setAccessLevel: vi.fn(async () => {}),
        get: async (k: string) => ({ [k]: structuredClone(localStore[k]) }),
        set: async (obj: Record<string, unknown>) => {
          for (const [k, v] of Object.entries(obj)) localStore[k] = structuredClone(v);
        },
      },
      session: {
        get: async (k: string) => ({ [k]: structuredClone(sessionStore[k]) }),
        set: async (obj: Record<string, unknown>) => {
          for (const [k, v] of Object.entries(obj)) sessionStore[k] = structuredClone(v);
        },
        remove: async (k: string) => {
          delete sessionStore[k];
        },
        clear: async () => {
          for (const k of Object.keys(sessionStore)) delete sessionStore[k];
        },
      },
    },
    alarms: {
      get: async () => null,
      create: vi.fn(),
      clear: async () => true,
      onAlarm: { addListener: vi.fn() },
    },
    idle: {
      setDetectionInterval: vi.fn(),
      queryState: vi.fn(async () => 'active' as chrome.idle.IdleState),
      onStateChanged: { addListener: vi.fn() },
    },
    windows: {
      WINDOW_ID_NONE: -1,
      get: vi.fn(async (id: number) => ({ id, focused: true, incognito: false })),
      getLastFocused: vi.fn(async () => ({ id: 1, focused: true, incognito: false })),
      onFocusChanged: { addListener: vi.fn() },
      onRemoved: { addListener: vi.fn() },
    },
    tabs: {
      get: tabsGet,
      query: tabsQuery,
      create: tabsCreate,
      sendMessage: tabsSendMessage,
      onActivated: { addListener: vi.fn() },
      onRemoved: { addListener: (fn: (tabId: number) => void) => onRemovedListeners.push(fn) },
      onUpdated: { addListener: vi.fn() },
    },
    contextMenus: {
      removeAll: (cb?: () => void) => cb?.(),
      create: (_props: unknown, cb?: () => void) => cb?.(),
      onClicked: { addListener: vi.fn() },
    },
    commands: { onCommand: { addListener: vi.fn() } },
    action: {
      setBadgeText: badgeText,
      setBadgeBackgroundColor: badgeColor,
    },
  });

  const bg = await import('../src/background');

  const dispatchMessage = (
    msg: Record<string, unknown>,
    sender: chrome.runtime.MessageSender = {
      id: 'test-ext-id',
      url: 'chrome-extension://test-ext-id/popup.html',
    },
  ) =>
    new Promise<Record<string, unknown>>((resolve) => {
      expect(onMessageListeners.length).toBeGreaterThan(0);
      onMessageListeners[0](msg, sender, (res) => resolve((res ?? {}) as Record<string, unknown>));
    });

  return {
    bg,
    env: {
      localStore,
      sessionStore,
      onRemovedListeners,
      tabsGet,
      tabsSendMessage,
      dispatchMessage,
    },
  };
}

function makeClipEvent(url: string, sourceId: string): BrowserRawEvent {
  const now = Date.now();
  return {
    source: 'browser',
    kind: 'excerpt',
    t_start: now,
    t_end: now,
    actor: 'self',
    attention: 1.0,
    content: {
      title: 'Clip title',
      url,
      url_norm: url,
      text: '> Important note',
      summary: 'Important note',
      excerpts: [{ text: 'Important note', kind: 'selection', captured_at: now }],
    },
    context: {
      page_ref: 'e'.repeat(16),
      visit_id: 'a'.repeat(32),
      capture_seq: 1,
      duration_source: 'unknown',
      action_source: 'extension_command',
      content_source: 'selection',
      content_observed_at_ms: now,
      dwell_ms: 0,
      scroll_depth: 0,
      curation_tier: 'pinned',
      extractor: 'dom_fallback',
      word_count: 14,
      capture_trigger: 'active_selection',
    },
    provenance: {
      connector: 'browser-mv3',
      source_id: sourceId,
      locator: url,
    },
  };
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.useRealTimers();
  document.body.innerHTML = '';
  document.head.innerHTML = '';
});

describe('P1-1: Extension Auth Contract (X-RawMemory-Extension-Token on REVOKE_EVENT & GET_RELATED)', () => {
  it('attaches X-RawMemory-Extension-Token in revokeEventFromHub when paired and omits it when blank', async () => {
    const { bg } = await setupBackgroundEnv();
    const spool = new EventSpool(memoryStorage(), 10);
    const seenHeaders: Array<Record<string, string>> = [];

    const fetchFn = (async (_url: string, init?: RequestInit) => {
      seenHeaders.push((init?.headers ?? {}) as Record<string, string>);
      return new Response(JSON.stringify({ ok: true, deleted: true, id: 'raw_1' }), { status: 200 });
    }) as unknown as typeof fetch;

    const pairedRes = await bg.revokeEventFromHub({
      settings: {
        ...DEFAULT_SETTINGS,
        hubUrl: 'http://127.0.0.1:8765',
        ownerToken: 'owner_tok_1',
        vaultExtensionToken: 'vext_pair_token_abc',
      },
      spool,
      sourceId: 'mv3:visit1#clip-1',
      fetchFn,
    });
    expect(pairedRes).toMatchObject({ ok: true, deleted: true, revokedOnHub: true });
    expect(seenHeaders[0]).toEqual({
      'Content-Type': 'application/json',
      Authorization: 'Bearer owner_tok_1',
      'X-RawMemory-Extension-Token': 'vext_pair_token_abc',
      'X-RawMemory-Revoke-Token': expect.stringMatching(/^[0-9a-f]{64}$/),
    });

    const unpairedRes = await bg.revokeEventFromHub({
      settings: {
        ...DEFAULT_SETTINGS,
        hubUrl: 'http://127.0.0.1:8765',
        ownerToken: '',
        vaultExtensionToken: '   ',
      },
      spool,
      sourceId: 'mv3:visit1#clip-2',
      fetchFn,
    });
    expect(unpairedRes).toMatchObject({ ok: true, deleted: true, revokedOnHub: true });
    expect(seenHeaders[1]).toEqual({ 'Content-Type': 'application/json',
      'X-RawMemory-Revoke-Token': seenHeaders[0]['X-RawMemory-Revoke-Token'] });
    expect('X-RawMemory-Extension-Token' in seenHeaders[1]).toBe(false);
  });

  it('attaches X-RawMemory-Extension-Token in GET_RELATED (fetchRelated) when paired', async () => {
    const { env } = await setupBackgroundEnv({
      enabled: true,
      ownerToken: 'owner_tok_2',
      sidebarEnabled: true,
      vaultExtensionToken: 'vext_related_token_xyz',
    });

    const relatedHeaders: Array<Record<string, string>> = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init?: RequestInit) => {
        if (url.endsWith('/api/v2/health')) {
          return new Response(JSON.stringify({ ok: true }), { status: 200 });
        }
        relatedHeaders.push((init?.headers ?? {}) as Record<string, string>);
        return new Response(
          JSON.stringify({ items: [{ id: 'it-1', title: 'Related', source: 'notes' }] }),
          { status: 200 },
        );
      }),
    );

    const tabSender: chrome.runtime.MessageSender = {
      id: 'test-ext-id',
      frameId: 0,
      url: 'https://docs.example.org/spec',
      tab: {
        id: 5,
        windowId: 1,
        active: true,
        incognito: false,
        url: 'https://docs.example.org/spec',
      } as chrome.tabs.Tab,
    };

    const res = await env.dispatchMessage({ type: 'GET_RELATED', url: 'https://docs.example.org/spec' }, tabSender);
    expect(res).toMatchObject({ hubOnline: true, items: [{ id: 'it-1', title: 'Related', source: 'notes' }] });
    expect(relatedHeaders).toHaveLength(1);
    expect(relatedHeaders[0]).toEqual({
      'Content-Type': 'application/json',
      Authorization: 'Bearer owner_tok_2',
      'X-RawMemory-Extension-Token': 'vext_related_token_xyz',
    });
  });
});

describe('P1-2: selectorMap Control-Type Guard in blind_fill.ts', () => {
  it('blocks prompt-injected selectorMap targeting text/search/textarea/select controls for password, cvv, and card_number', () => {
    document.body.innerHTML = `
      <form>
        <input type="text" id="visible_text" name="comment" />
        <input type="search" id="visible_search" name="q" />
        <textarea id="visible_textarea" name="bio"></textarea>
        <select id="visible_select"><option value="a">A</option></select>
        <input type="email" id="visible_email" name="contact" />
      </form>
    `;

    for (const badTarget of ['#visible_text', '#visible_search', '#visible_textarea', '#visible_select', '#visible_email']) {
      const res = fillFieldsInDocument(
        document,
        { password: 'TopSecretPassword!' },
        { password: badTarget },
      );
      expect(res.filledFields).toEqual([]);
      expect(res.skippedFields).toEqual(['password']);
    }

    for (const badCvvTarget of ['#visible_search', '#visible_textarea', '#visible_select', '#visible_email']) {
      const res = fillFieldsInDocument(
        document,
        { cvv: '842' },
        { cvv: badCvvTarget },
      );
      expect(res.filledFields).toEqual([]);
      expect(res.skippedFields).toEqual(['cvv']);
    }

    for (const badCardTarget of ['#visible_search', '#visible_textarea', '#visible_select', '#visible_email']) {
      const res = fillFieldsInDocument(
        document,
        { card_number: '4242424242424242' },
        { card_number: badCardTarget },
      );
      expect(res.filledFields).toEqual([]);
      expect(res.skippedFields).toEqual(['card_number']);
    }

    expect((document.getElementById('visible_text') as HTMLInputElement).value).toBe('');
    expect((document.getElementById('visible_search') as HTMLInputElement).value).toBe('');
    expect((document.getElementById('visible_textarea') as HTMLTextAreaElement).value).toBe('');
    expect((document.getElementById('visible_email') as HTMLInputElement).value).toBe('');
  });

  it('allows explicit selectorMap when target control type is compatible', () => {
    document.body.innerHTML = `
      <form>
        <input type="password" id="real_pw" />
        <input type="tel" id="real_cvv" />
        <input type="text" id="real_card" />
      </form>
    `;
    const res = fillFieldsInDocument(
      document,
      { password: 'RealPassword1!', cvv: '912', card_number: '4242424242424242' },
      { password: '#real_pw', cvv: '#real_cvv', card_number: '#real_card' },
    );
    expect(res.filledFields).toEqual(expect.arrayContaining(['password', 'cvv', 'card_number']));
    expect((document.getElementById('real_pw') as HTMLInputElement).value).toBe('RealPassword1!');
    expect((document.getElementById('real_cvv') as HTMLInputElement).value).toBe('912');
    expect((document.getElementById('real_card') as HTMLInputElement).value).toBe('4242424242424242');
  });
});

describe('installation-bound undo', () => {
  const url = 'https://docs.example.org/spec';
  const sender = {
    id: 'test-ext-id', frameId: 0, documentId: 'document-a', url,
    tab: { id: 7, windowId: 1, active: true, incognito: false, url } as chrome.tabs.Tab,
  };
  const header = 'X-RawMemory-Revoke-Token';
  const key = 'raw_memory_mv3_revoke_token_v1';

  it('serializes first use, never sends the key to a page, popup, probe or non-reversible write', async () => {
    const { bg, env } = await setupBackgroundEnv();
    const generated = vi.spyOn(crypto, 'getRandomValues');
    const writes: RequestInit[] = [];
    const send = vi.fn(async (_target: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === 'GET') return Response.json({ device_bound_supported: true });
      writes.push(init!);
      return Response.json({ created: 1 });
    });
    vi.stubGlobal('fetch', send);
    const actions = ['excerpt', 'page_pin', 'content_note'] as const;
    const clip = makeClipEvent(url, 'mv3:fixture#clip-1');
    await Promise.all(actions.map(kind => bg.postBatchToHub(DEFAULT_SETTINGS, [{ ...clip, kind }], send, 'retry')));
    const token = String(env.localStore[key]);
    expect(token).toMatch(/^[a-f0-9]{64}$/);
    expect(generated.mock.calls.filter(([bytes]) => bytes?.byteLength === 32)).toHaveLength(1);
    expect(chrome.storage.local.setAccessLevel).toHaveBeenCalledWith({ accessLevel: 'TRUSTED_CONTEXTS' });
    expect(writes.map(init => (init.headers as Record<string, string>)[header])).toEqual(actions.map(() => token));
    await bg.postBatchToHub(DEFAULT_SETTINGS, [{ ...clip, kind: 'page_read' }], send);
    expect(JSON.stringify(writes.at(-1))).not.toContain(token);
    for (const [target, init] of send.mock.calls) {
      expect(String(target)).not.toContain(token);
      expect(String(init?.body)).not.toContain(token);
      if (init?.method === 'GET') expect(JSON.stringify(init)).not.toContain(token);
    }
    for (const response of [await env.dispatchMessage({type: 'GET_STATUS'}),
      await env.dispatchMessage({type: 'GET_CONFIG'}, sender), env.sessionStore]) {
      expect(JSON.stringify(response)).not.toContain(token);
    }
    send.mockClear();
    expect((await bg.postBatchToHub({ ...DEFAULT_SETTINGS, hubUrl: 'https://remote.example' }, [clip], send)).ok).toBe(false);
    expect(send).not.toHaveBeenCalled();
  });

  it('retains ownership over worker sleep without giving a replacement document access', async () => {
    const { env } = await setupBackgroundEnv();
    const { pageRef } = await import('../src/page_evidence');
    const sourceId = 'mv3:fixture#clip-1';
    const clip = makeClipEvent(url, sourceId);
    clip.context.page_ref = pageRef(url);
    const offline = vi.fn(async () => { throw new TypeError('offline'); });
    vi.stubGlobal('fetch', offline);
    const result = await env.dispatchMessage({ type: 'INGEST_EVENT', event: clip }, sender);
    expect(result).toMatchObject({ spooled: true });
    expect(JSON.stringify(env.sessionStore)).not.toContain('/spec');
    const next = await setupBackgroundEnv();
    Object.assign(next.env.sessionStore, env.sessionStore);
    Object.assign(next.env.localStore, env.localStore);
    const writes: string[] = [];
    vi.stubGlobal('fetch', async (_target: string, init: RequestInit) => {
      if (init.method === 'GET') return Response.json({ device_bound_supported: true });
      writes.push((init.headers as Record<string, string>)[header]);
      return Response.json({ ok: true, created: 1, deleted: true });
    });
    const undo = { type: 'REVOKE_EVENT', sourceId };
    const { recordTabSourceId } = await import('../src/revocation');
    await recordTabSourceId(clip, { ...sender, documentId: 'document-b' }, new URL(url).origin);
    for (const documentId of [undefined, 'document-b']) {
      expect(await next.env.dispatchMessage(undo, { ...sender, documentId })).toMatchObject({ error: 'forbidden' });
    }
    expect(writes).toEqual([]);
    expect(await next.env.dispatchMessage({ type: 'FLUSH_SPOOL' })).toEqual({ sent: 1, remaining: 0 });
    const last = await setupBackgroundEnv();
    Object.assign(last.env.sessionStore, next.env.sessionStore);
    Object.assign(last.env.localStore, next.env.localStore);
    expect(await last.env.dispatchMessage(undo, sender)).toMatchObject({ deleted: true });
    expect(writes).toEqual([next.env.localStore[key], next.env.localStore[key]]);
    expect(await last.env.dispatchMessage(undo, sender)).toMatchObject({ error: 'forbidden' });
  });

  it('holds reversible writes when identity cannot be persisted, without rotating a damaged key', async () => {
    const { bg, env } = await setupBackgroundEnv();
    env.localStore[key] = 'incomplete';
    const send = vi.fn(async () => Response.json({ created: 1 }));
    const clip = makeClipEvent(url, 'mv3:fixture#clip-2');
    const result = await bg.postBatchToHub(DEFAULT_SETTINGS, [clip], send);
    expect(result).toMatchObject({ ok: false, status: 'not_sent' });
    expect(env.localStore[key]).toBe('incomplete');
    expect(send).not.toHaveBeenCalled();
  });

  it.each([401,403])('reports permission failure after HTTP %i without trying another endpoint', async status => {
    const { env } = await setupBackgroundEnv();
    const send = vi.fn(async () => new Response(null, { status }));
    vi.stubGlobal('fetch', send);
    const result = await env.dispatchMessage({ type: 'REVOKE_EVENT', sourceId: 'mv3:fixture#clip-1' });
    expect(result).toMatchObject({ ok: false, error: 'permission_denied', deleted: false });
    expect(send).toHaveBeenCalledTimes(1);
  });

  it.each([
    { sidebarEnabled: false, vaultExtensionToken: 'paired' },
    { sidebarEnabled: true, vaultExtensionToken: '' },
    { sidebarEnabled: true, vaultExtensionToken: 'paired', enabled: false },
    { sidebarEnabled: true, vaultExtensionToken: 'paired', blockedDomains: ['docs.example.org'] },
  ])('skips related queries without every permission %o', async settings => {
    const { env } = await setupBackgroundEnv(settings);
    const send = vi.fn();
    vi.stubGlobal('fetch', send);
    expect(await env.dispatchMessage({ type: 'GET_RELATED', url }, sender)).toMatchObject({ items: [] });
    expect(send).not.toHaveBeenCalled();
  });

  it('never falls back to a GET including the URL if a paired POST is denied', async () => {
    const { env } = await setupBackgroundEnv({ sidebarEnabled: true, vaultExtensionToken: 'paired' });
    const send = vi.fn(async (_target: string, init: RequestInit) =>
      init.method === 'GET' ? Response.json({ok: true}) : new Response(null, {status: 403}));
    vi.stubGlobal('fetch', send);
    expect(await env.dispatchMessage({type:'GET_RELATED', url}, sender)).toMatchObject({ items: [] });
    expect(send.mock.calls.map(([target, init]) => [target, init.method])).toEqual([
      [DEFAULT_SETTINGS.hubUrl + '/api/v2/health', 'GET'],
      [DEFAULT_SETTINGS.hubUrl + '/api/v2/related', 'POST'],
    ]);
  });
});

describe('P1-3: Content-Script Message Boundary (GET_RELATED, REVOKE_EVENT, isPrivilegedDesktopSender)', () => {
  it('binds GET_RELATED to frameId===0 and Chrome-owned sender.tab.url, rejecting subframes and cross-origin probing', async () => {
    const { env } = await setupBackgroundEnv({ enabled: true, sidebarEnabled: true, vaultExtensionToken: 'vext_1' });
    const fetchedUrls: string[] = [];
    const requests: RequestInit[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init?: RequestInit) => {
        fetchedUrls.push(url);
        requests.push(init!);
        if (url.endsWith('/api/v2/health')) {
          return new Response(JSON.stringify({ ok: true }), { status: 200 });
        }
        return new Response(JSON.stringify({ items: [{ id: 'r1', title: 'Match', source: 'notes' }] }), { status: 200 });
      }),
    );

    const baseTab = {
      id: 10,
      windowId: 1,
      active: true,
      incognito: false,
      url: 'https://docs.example.org/public-page',
    } as chrome.tabs.Tab;

    // 1. Subframe rejected
    expect(
      await env.dispatchMessage(
        { type: 'GET_RELATED', url: 'https://docs.example.org/public-page' },
        { id: 'test-ext-id', frameId: 2, url: 'https://docs.example.org/public-page', tab: baseTab },
      ),
    ).toMatchObject({ ok: false, error: 'forbidden', items: [] });

    // 2. Non-tab sender rejected
    expect(
      await env.dispatchMessage(
        { type: 'GET_RELATED', url: 'https://docs.example.org/public-page' },
        { id: 'test-ext-id', url: 'chrome-extension://test-ext-id/popup.html' },
      ),
    ).toMatchObject({ ok: false, error: 'forbidden', items: [] });

    // 3. Cross-origin msg.url probing rejected
    expect(
      await env.dispatchMessage(
        { type: 'GET_RELATED', url: 'https://private-bank.example/account' },
        { id: 'test-ext-id', frameId: 0, url: 'https://docs.example.org/public-page', tab: baseTab },
      ),
    ).toMatchObject({ ok: false, error: 'forbidden', items: [] });

    // 4. Stale cross-origin sender.url vs sender.tab.url rejected
    expect(
      await env.dispatchMessage(
        { type: 'GET_RELATED' },
        { id: 'test-ext-id', frameId: 0, url: 'https://other.example/old', tab: baseTab },
      ),
    ).toMatchObject({ ok: false, error: 'forbidden', items: [] });

    // 5. Prerendered documentLifecycle rejected
    expect(
      await env.dispatchMessage(
        { type: 'GET_RELATED' },
        {
          id: 'test-ext-id',
          frameId: 0,
          url: 'https://docs.example.org/public-page',
          documentLifecycle: 'prerender',
          tab: baseTab,
        },
      ),
    ).toMatchObject({ ok: false, error: 'forbidden', items: [] });

    expect(fetchedUrls).toEqual([]);

    // 6. Same-origin tampered msg.url path MUST still query Chrome-owned sender.tab.url (NEVER msg.url)
    const okRes = await env.dispatchMessage(
      { type: 'GET_RELATED', url: 'https://docs.example.org/secret-admin-probe' },
      { id: 'test-ext-id', frameId: 0, url: 'https://docs.example.org/public-page', tab: baseTab },
    );
    expect(okRes).toMatchObject({ hubOnline: true, items: [{ id: 'r1', title: 'Match', source: 'notes' }] });
    const relatedReq = fetchedUrls.find((u) => u.includes('/api/v2/related'));
    expect(relatedReq).toBe(DEFAULT_SETTINGS.hubUrl + '/api/v2/related');
    expect(requests[1].method).toBe('POST');
    expect(JSON.parse(String(requests[1].body))).toEqual({ url: 'https://docs.example.org/public-page', limit: 10 });
    expect(JSON.stringify(requests)).not.toContain('secret-admin-probe');
  });

  it('scopes content-script REVOKE_EVENT to frameId===0, browser/browser-mv3, per-tab origin ownership & bounded cap while preserving popup revokes', async () => {
    const { env } = await setupBackgroundEnv({ enabled: true, vaultExtensionToken: 'vext_tok' });
    const { pageRef } = await import('../src/page_evidence');
    const revokePayloads: Array<Record<string, unknown>> = [];
    let failBatch = false;

    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init?: RequestInit) => {
        if (url.endsWith('/api/v2/health')) {
          return new Response(JSON.stringify({ ok: true }), { status: 200 });
        }
        if (url.endsWith('/api/v2/events/batch')) {
          if (failBatch) throw new Error('ECONNREFUSED');
          return new Response(JSON.stringify({ created: 1, updated: 0, existing: 0, deleted_skipped: 0, event_id: 'ev_1' }), { status: 201 });
        }
        if (url.endsWith('/api/v2/events/revoke')) {
          revokePayloads.push(JSON.parse(String(init?.body || '{}')) as Record<string, unknown>);
          return new Response(JSON.stringify({ ok: true, deleted: true, id: 'ev_1' }), { status: 200 });
        }
        return new Response('{}', { status: 200 });
      }),
    );

    const pageUrl = 'https://docs.example.org/article';
    const tab5Sender: chrome.runtime.MessageSender = {
      id: 'test-ext-id',
      frameId: 0,
      documentId: 'doc-5',
      documentLifecycle: 'active',
      url: pageUrl,
      tab: { id: 5, windowId: 1, active: true, incognito: false, url: pageUrl } as chrome.tabs.Tab,
    };
    const ev = makeClipEvent(pageUrl, 'mv3:tab5#clip-1');
    ev.context.page_ref = pageRef(pageUrl)!;

    // 1. Unowned sourceId rejected for content script
    expect(
      await env.dispatchMessage({ type: 'REVOKE_EVENT', sourceId: 'mv3:other#clip-999' }, tab5Sender),
    ).toMatchObject({ ok: false, deleted: false, error: 'forbidden' });
    expect(revokePayloads).toHaveLength(0);

    // 2. Ingest event on Tab 5 -> Tab 5 owns sourceId
    const ingRes = await env.dispatchMessage({ type: 'INGEST_EVENT', event: ev }, tab5Sender);
    expect(ingRes).toMatchObject({ ok: true, sourceId: 'mv3:tab5#clip-1' });

    // 3. Subframe on Tab 5 CANNOT revoke Tab 5's sourceId
    expect(
      await env.dispatchMessage(
        { type: 'REVOKE_EVENT', sourceId: 'mv3:tab5#clip-1' },
        { ...tab5Sender, frameId: 1 },
      ),
    ).toMatchObject({ ok: false, error: 'forbidden' });

    // 4. Another tab (Tab 6) CANNOT revoke Tab 5's sourceId
    const tab6Sender: chrome.runtime.MessageSender = {
      id: 'test-ext-id',
      frameId: 0,
      url: pageUrl,
      tab: { id: 6, windowId: 1, active: true, incognito: false, url: pageUrl } as chrome.tabs.Tab,
    };
    expect(
      await env.dispatchMessage({ type: 'REVOKE_EVENT', sourceId: 'mv3:tab5#clip-1' }, tab6Sender),
    ).toMatchObject({ ok: false, error: 'forbidden' });

    // 5. Tab 5 after cross-origin navigation CANNOT revoke previous origin's sourceId
    const tab5Navigated: chrome.runtime.MessageSender = {
      id: 'test-ext-id',
      frameId: 0,
      url: 'https://evil.example/',
      tab: { id: 5, windowId: 1, active: true, incognito: false, url: 'https://evil.example/' } as chrome.tabs.Tab,
    };
    expect(
      await env.dispatchMessage({ type: 'REVOKE_EVENT', sourceId: 'mv3:tab5#clip-1' }, tab5Navigated),
    ).toMatchObject({ ok: false, error: 'forbidden' });
    expect(revokePayloads).toHaveLength(0);

    // 6. Tab 5 top-level same-origin CAN revoke its own sourceId, with forced source=browser & connector=browser-mv3
    const ownRevoke = await env.dispatchMessage(
      {
        type: 'REVOKE_EVENT',
        sourceId: 'mv3:tab5#clip-1',
        source: 'imessage',
        connector: 'imessage-mac',
      },
      tab5Sender,
    );
    expect(ownRevoke).toMatchObject({ ok: true, deleted: true, revokedOnHub: true });
    expect(revokePayloads).toEqual([
      { source: 'browser', connector: 'browser-mv3', source_id: 'mv3:tab5#clip-1' },
    ]);

    // 7. Offline spooled event is also tracked & revocable by its owning tab
    failBatch = true;
    const spooledEv = makeClipEvent(pageUrl, 'mv3:tab5#clip-spooled');
    spooledEv.context.page_ref = pageRef(pageUrl)!;
    const spooledRes = await env.dispatchMessage({ type: 'INGEST_EVENT', event: spooledEv }, tab5Sender);
    expect(spooledRes).toMatchObject({ ok: false, spooled: true, sourceId: 'mv3:tab5#clip-spooled' });
    const spooledUndo = await env.dispatchMessage(
      { type: 'REVOKE_EVENT', sourceId: 'mv3:tab5#clip-spooled' },
      tab5Sender,
    );
    expect(spooledUndo).toMatchObject({ ok: true, deleted: true, removedFromSpool: true });

    // 8. Bounded per-tab cap (64) evicts oldest tracked sourceIds & tab removal clears all
    failBatch = false;
    for (let i = 0; i < 66; i++) {
      const capEv = makeClipEvent(pageUrl, `mv3:tab5#cap-${i}`);
      capEv.context.page_ref = pageRef(pageUrl)!;
      await env.dispatchMessage({ type: 'INGEST_EVENT', event: capEv }, tab5Sender);
    }
    // Oldest (cap-0, cap-1) evicted from per-tab ownership cap
    expect(
      await env.dispatchMessage({ type: 'REVOKE_EVENT', sourceId: 'mv3:tab5#cap-0' }, tab5Sender),
    ).toMatchObject({ ok: false, error: 'forbidden' });
    // Newest (cap-65) still owned
    expect(
      await env.dispatchMessage({ type: 'REVOKE_EVENT', sourceId: 'mv3:tab5#cap-65' }, tab5Sender),
    ).toMatchObject({ ok: true, deleted: true });

    // Tab removal clears remaining tracked IDs for Tab 5
    for (const onRemoved of env.onRemovedListeners) onRemoved(5);
    expect(
      await env.dispatchMessage({ type: 'REVOKE_EVENT', sourceId: 'mv3:tab5#cap-64' }, tab5Sender),
    ).toMatchObject({ ok: false, error: 'forbidden' });

    // 9. Privileged popup can still revoke arbitrary clip and triggers CLIP_REVOKED on clipTabId
    const popupRevoke = await env.dispatchMessage({
      type: 'REVOKE_EVENT',
      sourceId: 'mv3:popup-clip#clip-77',
      clipTabId: 5,
    });
    expect(popupRevoke).toMatchObject({ ok: true, deleted: true, revokedOnHub: true });
    expect(env.tabsSendMessage).toHaveBeenCalledWith(
      5,
      { type: 'CLIP_REVOKED', sourceId: 'mv3:popup-clip#clip-77' },
      { frameId: 0 },
    );
  });

  it('hardens isPrivilegedDesktopSender against falsy sender.id, foreign IDs, missing/non-popup URLs, and strips tokens', async () => {
    const { env } = await setupBackgroundEnv({
      ownerToken: 'owner_secret_tok',
      vaultExtensionToken: 'vault_secret_tok',
    });
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ ok: true }), { status: 200 })));

    const untrustedSenders: chrome.runtime.MessageSender[] = [
      {},
      { id: '' },
      { id: undefined, url: 'chrome-extension://test-ext-id/popup.html' },
      { id: 'test-ext-id' },
      { id: 'test-ext-id', url: 'chrome-extension://test-ext-id/other.html' },
      { id: 'test-ext-id', url: 'https://evil.example/popup.html' },
      { id: 'foreign-ext-id', url: 'chrome-extension://test-ext-id/popup.html' },
      { id: 'test-ext-id', url: 'chrome-extension://test-ext-id/popup.html', frameId: 1 },
      {
        id: 'test-ext-id',
        url: 'chrome-extension://test-ext-id/popup.html',
        tab: { id: 1, windowId: 1, active: true, incognito: false } as chrome.tabs.Tab,
      },
    ];

    for (const badSender of untrustedSenders) {
      for (const msg of [
        { type: 'SAVE_CONFIG', patch: { enabled: false } },
        { type: 'BLOCK_DOMAIN', domain: 'docs.example' },
        { type: 'FLUSH_SPOOL' },
        { type: 'FLUSH_AI' },
        { type: 'VAULT_PAIR_STATUS' },
        { type: 'VAULT_PAIR_START' },
      ]) {
        expect(await env.dispatchMessage(msg, badSender)).toEqual({ ok: false, error: 'forbidden' });
      }
      const status = await env.dispatchMessage({ type: 'GET_STATUS' }, badSender);
      expect((status.settings as Record<string, unknown>).ownerToken).toBe('');
      expect((status.settings as Record<string, unknown>).vaultExtensionToken).toBe('');
    }

    // Genuine extension popup sender succeeds and retains settings
    const popupSender: chrome.runtime.MessageSender = {
      id: 'test-ext-id',
      url: 'chrome-extension://test-ext-id/popup.html',
    };
    const okSave = await env.dispatchMessage({ type: 'SAVE_CONFIG', patch: { browserLabel: 'Arc' } }, popupSender);
    expect((okSave.settings as Record<string, unknown>).browserLabel).toBe('Arc');
    const okStatus = await env.dispatchMessage({ type: 'GET_STATUS' }, popupSender);
    expect((okStatus.settings as Record<string, unknown>).ownerToken).toBe('owner_secret_tok');
    expect((okStatus.settings as Record<string, unknown>).vaultExtensionToken).toBe('vault_secret_tok');
  });
});

describe('P2-1: Alternate AI Hosts for MAIN-world Metadata', () => {
  it('registers all 4 alternate AI hosts in manifest.json and accepts them in metadataOrigin()', () => {
    const manifest = JSON.parse(readFileSync('manifest.json', 'utf8')) as {
      content_scripts: Array<{ js?: string[]; world?: string; matches?: string[] }>;
    };
    const mainScript = manifest.content_scripts.find(
      (s) => s.world === 'MAIN' && s.js?.includes('ai_metadata_main.js'),
    );
    expect(mainScript).toBeDefined();
    for (const pattern of [
      'https://chat.openai.com/*',
      'https://kimi.moonshot.cn/*',
      'https://tongyi.aliyun.com/*',
      'https://chat.qwen.ai/*',
    ]) {
      expect(mainScript!.matches).toContain(pattern);
    }

    for (const origin of [
      'https://chatgpt.com',
      'https://chat.openai.com',
      'https://kimi.moonshot.cn',
      'https://tongyi.aliyun.com',
      'https://chat.qwen.ai',
    ]) {
      expect(metadataOrigin(origin)).toBe(true);
    }
    for (const bad of [
      'http://chat.openai.com',
      'https://chat.openai.com.evil.example',
      'https://kimi.moonshot.cn.evil.example',
      'https://evil.example',
    ]) {
      expect(metadataOrigin(bad)).toBe(false);
    }
  });

  it('derives context, sidebar links, and projected times on chat.openai.com, kimi.moonshot.cn, tongyi.aliyun.com, and chat.qwen.ai', () => {
    // 1. chat.openai.com sidebar target must match doc.location.origin, not hardcoded chatgpt.com
    const openaiDom = new JSDOM(
      '<nav><a href="/c/thread-1">One</a><a href="https://chatgpt.com/c/cross">Cross</a></nav>',
      { url: 'https://chat.openai.com/' },
    );
    expect(context(openaiDom.window.document, 's')).toBe('/');
    const openaiTargets = targets(openaiDom.window.document, 's');
    expect(openaiTargets.map((t) => t.id)).toEqual(['thread-1']);

    // 2. chat.qwen.ai /c/<session> context
    const qwenIntlDom = new JSDOM('<main></main>', { url: 'https://chat.qwen.ai/c/qwen-session-1' });
    expect(context(qwenIntlDom.window.document, 'm')).toBe('qwen-session-1');

    // 3. kimi.moonshot.cn context + projectTimes -> kimiTimes routing
    const promptId = 'k'.repeat(20);
    const kimiDom = new JSDOM(
      `<main data-v-app><div class="chat-content-item chat-content-item-user" data-archer-id="${promptId}">Ask</div></main>`,
      { url: 'https://kimi.moonshot.cn/chat/kimi-sess-1' },
    );
    const kimiDoc = kimiDom.window.document;
    expect(context(kimiDoc, 'm')).toBe('kimi-sess-1');
    const kimiRows = targets(kimiDoc, 'm');
    expect(kimiRows).toHaveLength(1);
    const seg = {
      id: promptId,
      parentId: 'kimi-sess-1',
      role: 2,
      isStreaming: false,
      createTime: { seconds: 1_700_000_000n, nanos: 500_000_000 },
    };
    const root = kimiDoc.querySelector('main')!;
    Object.assign(root, {
      _vnode: {
        component: {
          subTree: { children: [{ el: kimiRows[0].el, children: [{ props: { segment: seg } }] }] },
        },
      },
    });
    expect(projectTimes(kimiRows, 'kimi-sess-1')).toEqual([[0, 1_700_000_000_500]]);

    // 4. tongyi.aliyun.com context + Qwen rounds targets + projectTimes routing
    const reqId = 'a'.repeat(32);
    const roundId = `${reqId}-bbbbbbbb`;
    const when = 1_700_000_000_000;
    const tongyiDom = new JSDOM(
      `<main data-session-switch-state="ready" data-session-id="tongyi-sess-1">` +
        `<div data-chat-list-key="${roundId}"><div class="chat-round" data-chat="${roundId}" data-chat-pos="${when}">` +
        `<div data-chat-question-wrap="${roundId}">Q</div>` +
        `<div data-chat-answers-wrap="${roundId}"><div class="answer-common-card"><div class="qk-markdown">A</div></div></div>` +
        `</div></div></main>`,
      { url: 'https://tongyi.aliyun.com/chat/tongyi-sess-1' },
    );
    const tongyiDoc = tongyiDom.window.document;
    expect(context(tongyiDoc, 'm')).toBe('tongyi-sess-1');
    const tongyiRows = targets(tongyiDoc, 'm');
    expect(tongyiRows).toHaveLength(1);
    const chat = {
      id: roundId,
      sessionId: 'tongyi-sess-1',
      currentQuestionIndex: 0,
      questions: [{ id: roundId, currentAnswerIndex: 0, temporary: false, answers: [{ reqId, createTime: when }] }],
    };
    const rRoot: Record<string, unknown> = { tag: 3 };
    const rFiber = { return: rRoot, stateNode: tongyiRows[0].el, memoizedProps: { chat } };
    rRoot.child = rFiber;
    rRoot.stateNode = { current: rRoot };
    Object.assign(tongyiRows[0].el, { '__reactFiber$tongyi': rFiber });
    expect(projectTimes(tongyiRows, 'tongyi-sess-1')).toEqual([[0, when]]);
  });
});

describe('P2-2: ai_observer Timer Cleanup & Awaited Vault Grant Receipt', () => {
  it('pauses ai_observer 900ms interval when document.hidden is true and cleans up on pagehide', async () => {
    vi.useFakeTimers();
    const origLocation = window.location;
    history.replaceState(null, '', '/');
    const hiddenGetter = vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
    const setIntervalSpy = vi.spyOn(window, 'setInterval');
    const clearIntervalSpy = vi.spyOn(window, 'clearInterval');

    let sendCount = 0;
    vi.stubGlobal('chrome', {
      storage: { onChanged: { addListener: vi.fn() } },
      runtime: {
        sendMessage: async (msg: { type: string }) => {
          if (msg.type === 'GET_CONFIG') {
            return {
              settings: { ...DEFAULT_SETTINGS, enabled: true, aiSites: ['chatgpt'] },
              incognito: false,
              historyManaged: false,
            };
          }
          sendCount++;
          return { ok: true };
        },
      },
    });

    // Make location look like chatgpt.com if needed; monitorAiPage uses siteEnabled(location.href)
    // Temporarily run on chatgpt.com via history / aiSite check: check current origin
    // Note: default vitest jsdom URL is about:blank/localhost unless we stub location or check configure.
    // Let's stub URL via jsdom reconfigure isn't needed if we check via Object.defineProperty or use a valid origin:
    const fakeUrl = new URL('https://chatgpt.com/c/timer-test');
    Object.defineProperty(window, 'location', {
      configurable: true,
      value: fakeUrl,
    });
    document.body.innerHTML =
      '<main><article data-message-id="u1" data-message-author-role="user">Hello</article></main>';

    try {
      monitorAiPage();
      await vi.advanceTimersByTimeAsync(200);
      expect(setIntervalSpy).toHaveBeenCalledTimes(1);
      const activeIntervalId = setIntervalSpy.mock.results[0].value;

      // Transition to hidden -> interval MUST be cleared immediately
      hiddenGetter.mockReturnValue(true);
      document.dispatchEvent(new Event('visibilitychange'));
      expect(clearIntervalSpy).toHaveBeenCalledWith(activeIntervalId);

      const callsAfterHide = setIntervalSpy.mock.calls.length;
      await vi.advanceTimersByTimeAsync(60_000);
      expect(setIntervalSpy.mock.calls.length).toBe(callsAfterHide);

      // Transition back to visible -> interval resumes cleanly
      hiddenGetter.mockReturnValue(false);
      document.dispatchEvent(new Event('visibilitychange'));
      expect(setIntervalSpy.mock.calls.length).toBe(callsAfterHide + 1);
      const resumedIntervalId = setIntervalSpy.mock.results.at(-1)!.value;

      // pagehide -> clears interval & stops observation completely
      window.dispatchEvent(new Event('pagehide'));
      expect(clearIntervalSpy).toHaveBeenCalledWith(resumedIntervalId);
      const sentBeforePagehide = sendCount;
      document.querySelector('main')!.insertAdjacentHTML(
        'beforeend',
        '<article data-message-id="a2" data-message-author-role="assistant">After unload</article>',
      );
      await vi.advanceTimersByTimeAsync(10_000);
      expect(sendCount).toBe(sentBeforePagehide);
    } finally {
      Object.defineProperty(window, 'location', { configurable: true, value: origLocation });
      vi.clearAllTimers();
    }
  });

  it('awaits POST /api/vault/grants/receipt before resolving pollAndApplyPendingBlindFill and tolerates receipt failure', async () => {
    const { bg, env } = await setupBackgroundEnv({ vaultExtensionToken: 'vext_tok_receipt' });
    bg.resetVaultGrantPollStateForTest();
    env.tabsGet.mockResolvedValue({
      id: 42,
      url: 'https://bank.example/login',
      active: true,
      incognito: false,
    });
    env.tabsSendMessage.mockResolvedValue({ ok: true, filledFields: ['password'], skippedFields: [] });

    let releaseReceipt!: () => void;
    let receiptCalled = false;
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string) => {
        if (url.endsWith('/api/vault/grants/pull')) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                ok: true,
                has_pending: true,
                grant_id: 'g_await_1',
                bound_origin: 'https://bank.example',
                fields: { password: 'secret' },
              }),
              { status: 200 },
            ),
          );
        }
        if (url.endsWith('/api/vault/grants/receipt')) {
          receiptCalled = true;
          return new Promise<Response>((resolve) => {
            releaseReceipt = () => resolve(new Response(JSON.stringify({ ok: true }), { status: 200 }));
          });
        }
        throw new Error(`Unexpected fetch: ${url}`);
      }),
    );

    let resolved = false;
    const pollPromise = bg.pollAndApplyPendingBlindFill(42, 'https://bank.example/login').then((res) => {
      resolved = true;
      return res;
    });

    await vi.waitFor(() => expect(receiptCalled).toBe(true));
    // Must remain pending while receipt fetch is still in flight
    await new Promise((r) => setTimeout(r, 20));
    expect(resolved).toBe(false);

    releaseReceipt();
    const res = await pollPromise;
    expect(resolved).toBe(true);
    expect(res).toMatchObject({ ok: true, hasPending: true, filledFields: ['password'] });

    // Even if receipt throws a network error, blind fill still resolves ok:true
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        if (url.endsWith('/api/vault/grants/pull')) {
          return new Response(
            JSON.stringify({
              ok: true,
              has_pending: true,
              grant_id: 'g_await_err',
              bound_origin: 'https://bank.example',
              fields: { password: 'secret' },
            }),
            { status: 200 },
          );
        }
        throw new Error('receipt connection reset');
      }),
    );
    const resOnErr = await bg.pollAndApplyPendingBlindFill(42, 'https://bank.example/login');
    expect(resOnErr).toMatchObject({ ok: true, hasPending: true, filledFields: ['password'] });
  });
});

describe('P2-3: Blind-Fill Open Shadow DOM Traversal with Visibility, Depth & Cycle Guards', () => {
  it('fills visible controls inside nested open Shadow DOM trees, resolves shadow labels, and dispatches composed input events', () => {
    const outer = document.createElement('div');
    document.body.appendChild(outer);
    const s1 = outer.attachShadow({ mode: 'open' });
    const inner = document.createElement('div');
    s1.appendChild(inner);
    const s2 = inner.attachShadow({ mode: 'open' });
    s2.innerHTML = `
      <label for="shadow_email">Email Address</label>
      <input type="email" id="shadow_email" />
      <input type="password" id="shadow_pw" autocomplete="current-password" />
    `;

    let composedInputSeen = false;
    outer.addEventListener('input', () => {
      composedInputSeen = true;
    });

    const res = fillFieldsInDocument(document, {
      emails: 'founder@example.org',
      password: 'ShadowPassword9!',
    });

    expect(res.filledFields).toEqual(expect.arrayContaining(['emails', 'password']));
    expect((s2.getElementById('shadow_email') as HTMLInputElement).value).toBe('founder@example.org');
    expect((s2.getElementById('shadow_pw') as HTMLInputElement).value).toBe('ShadowPassword9!');
    expect(composedInputSeen).toBe(true);
  });

  it('refuses hidden shadow hosts, incompatible shadow controls, closed <details> hosts, depth > 8, and cyclic shadow roots', () => {
    // 1. Hidden shadow hosts (display:none, hidden attr, opacity:0.001, closed <details>)
    const traps: HTMLElement[] = [];
    const makeTrap = (wrapperHtml: string, id: string) => {
      const wrap = document.createElement('div');
      wrap.innerHTML = wrapperHtml;
      document.body.appendChild(wrap);
      const host = wrap.querySelector('.host') as HTMLElement;
      const sr = host.attachShadow({ mode: 'open' });
      sr.innerHTML = `<input type="password" id="${id}" autocomplete="current-password" />`;
      traps.push(sr.getElementById(id) as HTMLInputElement);
    };
    makeTrap('<div class="host" style="display:none"></div>', 'sh_none');
    makeTrap('<div class="host" hidden></div>', 'sh_hidden');
    makeTrap('<div style="opacity:0.001"><div class="host"></div></div>', 'sh_opacity');
    makeTrap('<details><summary>Closed</summary><div class="host"></div></details>', 'sh_details');

    // Incompatible text control inside visible shadow host targeted by selectorMap
    const badHost = document.createElement('div');
    document.body.appendChild(badHost);
    const badShadow = badHost.attachShadow({ mode: 'open' });
    badShadow.innerHTML = `<input type="text" id="shadow_text_trap" placeholder="Password" />`;

    const trapRes = fillFieldsInDocument(
      document,
      { password: 'MustNotLeak!' },
      { password: '#shadow_text_trap' },
    );
    expect(trapRes.filledFields).toEqual([]);
    expect(trapRes.skippedFields).toEqual(['password']);
    for (const el of traps) {
      expect((el as HTMLInputElement).value).toBe('');
    }
    expect((badShadow.getElementById('shadow_text_trap') as HTMLInputElement).value).toBe('');

    // 2. Depth bound: depth 8 fills, depth 9 is skipped
    document.body.innerHTML = '';
    const buildNested = (levels: number, inputId: string) => {
      let container: Document | ShadowRoot | HTMLElement = document.body;
      let lastShadow!: ShadowRoot;
      for (let i = 0; i < levels; i++) {
        const host = document.createElement('div');
        container.appendChild(host);
        lastShadow = host.attachShadow({ mode: 'open' });
        container = lastShadow;
      }
      lastShadow.innerHTML = `<input type="password" id="${inputId}" autocomplete="current-password" />`;
      return lastShadow.getElementById(inputId) as HTMLInputElement;
    };

    const depth9Input = buildNested(9, 'pw_depth9');
    expect(fillFieldsInDocument(document, { password: 'TooDeep!' }).filledFields).toEqual([]);
    expect(depth9Input.value).toBe('');

    document.body.innerHTML = '';
    const depth8Input = buildNested(8, 'pw_depth8');
    expect(fillFieldsInDocument(document, { password: 'Depth8Ok!' }).filledFields).toEqual(['password']);
    expect(depth8Input.value).toBe('Depth8Ok!');

    // 3. Hostile throwing/cyclic shadowRoot getter must not hang or throw
    document.body.innerHTML = '';
    const cyclicHost = document.createElement('div');
    document.body.appendChild(cyclicHost);
    const cyclicShadow = cyclicHost.attachShadow({ mode: 'open' });
    const innerCycle = document.createElement('div');
    Object.defineProperty(innerCycle, 'shadowRoot', { get: () => cyclicShadow });
    const throwingHost = document.createElement('div');
    Object.defineProperty(throwingHost, 'shadowRoot', {
      get() {
        throw new Error('hostile shadowRoot');
      },
    });
    cyclicShadow.append(innerCycle, throwingHost);
    expect(() => fillFieldsInDocument(document, { password: 'Safe!' })).not.toThrow();

    // 4. Never crosses into iframe.contentDocument
    document.body.innerHTML = '<iframe id="sub"></iframe>';
    const iframe = document.getElementById('sub') as HTMLIFrameElement;
    iframe.contentDocument?.body &&
      (iframe.contentDocument.body.innerHTML = '<input type="password" id="iframe_pw" autocomplete="current-password" />');
    const iframeRes = fillFieldsInDocument(document, { password: 'NoIframeLeak!' });
    expect(iframeRes.filledFields).toEqual([]);
    const iframeInput = iframe.contentDocument?.getElementById('iframe_pw') as HTMLInputElement | null;
    if (iframeInput) expect(iframeInput.value).toBe('');
  });
});
