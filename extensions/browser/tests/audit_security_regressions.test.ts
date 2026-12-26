import { afterEach, describe, expect, it, vi } from 'vitest';
import { fillFieldsInDocument } from '../src/blind_fill';
import { feedAllowed, feedSite, type FeedRecipe } from '../src/feed_recipe';
import { mayDeliver } from '../src/observations';
import { EventSpool, type KeyValueStorage } from '../src/spool';
import {
  DEFAULT_SETTINGS,
  isLocalHubUrl,
  isSafeLocalHubPageUrl,
  parseSettings,
  type BrowserRawEvent,
} from '../src/types';
import { VaultPairingStore } from '../src/vault_pairing';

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

interface MockBackgroundEnv {
  localStore: Record<string, unknown>;
  onMessageListeners: Array<
    (msg: Record<string, unknown>, sender: chrome.runtime.MessageSender, sendResponse: (res: unknown) => void) => boolean | void
  >;
  onInstalledListeners: Array<() => void>;
  tabsGet: ReturnType<typeof vi.fn>;
  tabsSendMessage: ReturnType<typeof vi.fn>;
  tabsCreate: ReturnType<typeof vi.fn>;
  tabsQuery: ReturnType<typeof vi.fn>;
  windowsGet: ReturnType<typeof vi.fn>;
  windowsGetLastFocused: ReturnType<typeof vi.fn>;
  idleQueryState: ReturnType<typeof vi.fn>;
  badgeText: ReturnType<typeof vi.fn>;
  badgeColor: ReturnType<typeof vi.fn>;
  contextMenusCreate: ReturnType<typeof vi.fn>;
  contextMenusRemoveAll: ReturnType<typeof vi.fn>;
  dispatchMessage: (msg: Record<string, unknown>, sender?: chrome.runtime.MessageSender) => Promise<Record<string, unknown>>;
}

async function setupBackgroundEnv(initialSettings: Record<string, unknown> = {}) {
  vi.resetModules();
  const localStore: Record<string, unknown> = {
    context_hub_settings_v1: { ...DEFAULT_SETTINGS, ...initialSettings },
  };
  const sessionStore: Record<string, unknown> = {};
  const onMessageListeners: MockBackgroundEnv['onMessageListeners'] = [];
  const onInstalledListeners: Array<() => void> = [];
  const tabsGet = vi.fn();
  const tabsSendMessage = vi.fn(async () => ({}));
  const tabsCreate = vi.fn(async () => ({}));
  const tabsQuery = vi.fn(async () => [] as Array<Partial<chrome.tabs.Tab>>);
  const windowsGet = vi.fn(async (id: number) => ({ id, focused: true, incognito: false }));
  const windowsGetLastFocused = vi.fn(async () => ({ id: 1, focused: true, incognito: false }));
  const idleQueryState = vi.fn(async () => 'active' as chrome.idle.IdleState);
  const badgeText = vi.fn(async () => {});
  const badgeColor = vi.fn(async () => {});
  const contextMenusCreate = vi.fn((_props: unknown, cb?: () => void) => {
    cb?.();
  });
  const contextMenusRemoveAll = vi.fn((cb?: () => void) => {
    cb?.();
  });

  vi.stubGlobal('chrome', {
    runtime: {
      id: 'test-ext-id',
      lastError: undefined,
      getURL: (p: string) => `chrome-extension://test-ext-id/${p}`,
      onInstalled: { addListener: (fn: () => void) => onInstalledListeners.push(fn) },
      onStartup: { addListener: vi.fn() },
      onMessage: { addListener: (fn: MockBackgroundEnv['onMessageListeners'][number]) => onMessageListeners.push(fn) },
    },
    storage: {
      local: {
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
      queryState: idleQueryState,
      onStateChanged: { addListener: vi.fn() },
    },
    windows: {
      WINDOW_ID_NONE: -1,
      get: windowsGet,
      getLastFocused: windowsGetLastFocused,
      onFocusChanged: { addListener: vi.fn() },
      onRemoved: { addListener: vi.fn() },
    },
    tabs: {
      get: tabsGet,
      query: tabsQuery,
      create: tabsCreate,
      sendMessage: tabsSendMessage,
      onActivated: { addListener: vi.fn() },
      onRemoved: { addListener: vi.fn() },
      onUpdated: { addListener: vi.fn() },
    },
    contextMenus: {
      removeAll: contextMenusRemoveAll,
      create: contextMenusCreate,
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
    sender: chrome.runtime.MessageSender = { id: 'test-ext-id', url: 'chrome-extension://test-ext-id/popup.html' },
  ) =>
    new Promise<Record<string, unknown>>((resolve) => {
      expect(onMessageListeners.length).toBeGreaterThan(0);
      onMessageListeners[0](msg, sender, (res) => resolve((res ?? {}) as Record<string, unknown>));
    });

  return {
    bg,
    env: {
      localStore,
      onMessageListeners,
      onInstalledListeners,
      tabsGet,
      tabsSendMessage,
      tabsCreate,
      tabsQuery,
      windowsGet,
      windowsGetLastFocused,
      idleQueryState,
      badgeText,
      badgeColor,
      contextMenusCreate,
      contextMenusRemoveAll,
      dispatchMessage,
    } satisfies MockBackgroundEnv,
  };
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.useRealTimers();
  document.documentElement.removeAttribute('style');
  document.head.innerHTML = '';
  document.body.innerHTML = '';
});

describe('P0-6: MV3 Blind-Fill cross-origin navigation TOCTOU & fill-time origin binding', () => {
  it('aborts pollAndApplyPendingBlindFill if the tab navigates cross-origin or becomes incognito while /grants/pull is in flight', async () => {
    const { bg, env } = await setupBackgroundEnv({ vaultExtensionToken: 'vext_tok_1' });
    let getCount = 0;
    env.tabsGet.mockImplementation(async (tabId: number) => {
      getCount += 1;
      // First check before /grants/pull matches original origin; second check right before sendMessage sees cross-origin navigation
      if (getCount === 1) {
        return { id: tabId, url: 'https://bank.example/login', active: true, incognito: false };
      }
      return { id: tabId, url: 'https://attacker.evil/steal', active: true, incognito: false };
    });
    const fetchMock = vi.fn(async () =>
      new Response(
        JSON.stringify({
          ok: true,
          has_pending: true,
          grant_id: 'g_1',
          bound_origin: 'https://bank.example',
          fields: { password: 'super-secret-password' },
        }),
        { status: 200 },
      ),
    );
    vi.stubGlobal('fetch', fetchMock);

    const res = await bg.pollAndApplyPendingBlindFill(42, 'https://bank.example/login');
    expect(res.ok).toBe(false);
    expect(res.error).toMatch(/cross-origin/i);
    expect(env.tabsSendMessage).not.toHaveBeenCalled();

    // Incognito flip between pull and sendMessage also blocks fill
    getCount = 0;
    env.tabsGet.mockImplementation(async (tabId: number) => {
      getCount += 1;
      return { id: tabId, url: 'https://bank.example/login', active: true, incognito: getCount > 1 };
    });
    const resIncog = await bg.pollAndApplyPendingBlindFill(42, 'https://bank.example/login');
    expect(resIncog.ok).toBe(false);
    expect(env.tabsSendMessage).not.toHaveBeenCalled();
  });

  it('rejects mismatched or missing bound_origin on /grants/pull and passes frameId:0 + expectedOrigin on match', async () => {
    const { bg, env } = await setupBackgroundEnv({ vaultExtensionToken: 'vext_tok_1' });
    env.tabsGet.mockResolvedValue({ id: 42, url: 'https://bank.example/login', active: true, incognito: false });

    for (const badOrigin of [undefined, '', 'https://other.example']) {
      vi.stubGlobal(
        'fetch',
        vi.fn(async () =>
          new Response(
            JSON.stringify({
              ok: true,
              has_pending: true,
              grant_id: 'g_bad',
              ...(badOrigin !== undefined ? { bound_origin: badOrigin } : {}),
              fields: { password: 'secret' },
            }),
            { status: 200 },
          ),
        ),
      );
      const res = await bg.pollAndApplyPendingBlindFill(42, 'https://bank.example/login');
      expect(res.ok).toBe(false);
      expect(res.error).toMatch(/bound_origin/i);
      expect(env.tabsSendMessage).not.toHaveBeenCalled();
    }

    // Valid matching bound_origin sends { frameId: 0 } and expectedOrigin + strict fetch flags
    const fetchCalls: Array<{ url: string; init?: RequestInit }> = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init?: RequestInit) => {
        fetchCalls.push({ url, init });
        return new Response(
          JSON.stringify({
            ok: true,
            has_pending: true,
            grant_id: 'g_ok',
            bound_origin: 'https://bank.example',
            fields: { password: 'secret' },
          }),
          { status: 200 },
        );
      }),
    );
    env.tabsSendMessage.mockResolvedValueOnce({ ok: true, filledFields: ['password'], skippedFields: [] });
    const okRes = await bg.pollAndApplyPendingBlindFill(42, 'https://bank.example/login');
    expect(okRes).toMatchObject({ ok: true, hasPending: true, boundOrigin: 'https://bank.example', filledFields: ['password'] });
    expect(env.tabsSendMessage).toHaveBeenCalledWith(
      42,
      expect.objectContaining({
        type: 'APPLY_BLIND_FILL',
        expectedOrigin: 'https://bank.example',
      }),
      { frameId: 0 },
    );
    expect(fetchCalls[0].init).toMatchObject({ redirect: 'error', credentials: 'omit' });
  });

  it('aborts VAULT_BLIND_FILL on cross-origin navigation TOCTOU or bound_origin mismatch and passes frameId:0 + expectedOrigin', async () => {
    const { env } = await setupBackgroundEnv({ vaultExtensionToken: 'vext_tok_1' });
    let calls = 0;
    env.tabsGet.mockImplementation(async (tabId: number) => {
      calls += 1;
      return {
        id: tabId,
        url: calls === 1 ? 'https://checkout.example/pay' : 'https://evil.example/phish',
        active: true,
        incognito: false,
      };
    });
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        new Response(
          JSON.stringify({
            ok: true,
            bound_origin: 'https://checkout.example',
            fields: { card_number: '4242424242424242' },
          }),
          { status: 200 },
        ),
      ),
    );
    const res = await env.dispatchMessage({
      type: 'VAULT_BLIND_FILL',
      grantToken: 'tok_1',
      tabId: 9,
      pageUrl: 'https://checkout.example/pay',
    });
    expect(res.ok).toBe(false);
    expect(res.error).toMatch(/cross-origin/i);
    expect(env.tabsSendMessage).not.toHaveBeenCalled();

    // Missing bound_origin rejected
    env.tabsGet.mockResolvedValue({ id: 9, url: 'https://checkout.example/pay', active: true, incognito: false });
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        new Response(JSON.stringify({ ok: true, fields: { card_number: '4242424242424242' } }), { status: 200 }),
      ),
    );
    const missingOrigin = await env.dispatchMessage({
      type: 'VAULT_BLIND_FILL',
      grantToken: 'tok_2',
      tabId: 9,
      pageUrl: 'https://checkout.example/pay',
    });
    expect(missingOrigin.ok).toBe(false);
    expect(missingOrigin.error).toMatch(/bound_origin/i);
    expect(env.tabsSendMessage).not.toHaveBeenCalled();

    // Matching origin succeeds with expectedOrigin + frameId: 0
    vi.stubGlobal(
      'fetch',
      vi.fn(async (_url: string, init?: RequestInit) => {
        expect(init).toMatchObject({ redirect: 'error', credentials: 'omit' });
        return new Response(
          JSON.stringify({
            ok: true,
            bound_origin: 'https://checkout.example',
            fields: { card_number: '4242424242424242' },
          }),
          { status: 200 },
        );
      }),
    );
    env.tabsSendMessage.mockResolvedValueOnce({ filledFields: ['card_number'], skippedFields: [] });
    const okRes = await env.dispatchMessage({
      type: 'VAULT_BLIND_FILL',
      grantToken: 'tok_3',
      tabId: 9,
      pageUrl: 'https://checkout.example/pay',
    });
    expect(okRes).toMatchObject({ ok: true, boundOrigin: 'https://checkout.example', filledFields: ['card_number'] });
    expect(env.tabsSendMessage).toHaveBeenCalledWith(
      9,
      expect.objectContaining({
        type: 'APPLY_BLIND_FILL',
        boundOrigin: 'https://checkout.example',
        expectedOrigin: 'https://checkout.example',
      }),
      { frameId: 0 },
    );
  });

  it('content.ts rejects APPLY_BLIND_FILL on missing/mismatched origin, wrong sender, or non-top frame', async () => {
    vi.resetModules();
    const listeners: Array<(msg: Record<string, unknown>, sender: unknown, sendResponse: (r: unknown) => void) => boolean> = [];
    vi.stubGlobal('chrome', {
      runtime: {
        id: 'test-ext-id',
        onMessage: { addListener: (fn: (msg: Record<string, unknown>, sender: unknown, sendResponse: (r: unknown) => void) => boolean) => listeners.push(fn) },
        sendMessage: vi.fn(async () => ({ settings: { ...DEFAULT_SETTINGS, enabled: false }, windowFocused: false, userActive: false, incognito: false })),
      },
      storage: { onChanged: { addListener: vi.fn() } },
    });
    await import('../src/content');
    document.body.innerHTML = `<form><input type="password" id="pw" autocomplete="current-password" /></form>`;
    const pw = document.getElementById('pw') as HTMLInputElement;

    const sendToContent = (msg: Record<string, unknown>, sender: Record<string, unknown> = { id: 'test-ext-id' }) =>
      new Promise<unknown>((resolve) => {
        listeners[0](msg, sender, (res) => resolve(res));
      });

    // Missing origin -> rejected
    const rMissing = await sendToContent({ type: 'APPLY_BLIND_FILL', fields: { password: 'secret' } });
    expect(rMissing).toBeNull();
    expect(pw.value).toBe('');

    // Mismatched expectedOrigin -> rejected
    const rWrong = await sendToContent({
      type: 'APPLY_BLIND_FILL',
      fields: { password: 'secret' },
      expectedOrigin: 'https://other.invalid',
    });
    expect(rWrong).toBeNull();
    expect(pw.value).toBe('');

    // Wrong sender ID -> rejected
    const rForeign = await sendToContent(
      { type: 'APPLY_BLIND_FILL', fields: { password: 'secret' }, boundOrigin: window.location.origin },
      { id: 'other-ext-id' },
    );
    expect(rForeign).toBeNull();
    expect(pw.value).toBe('');

    // Non-top frame (window.self !== window.top) -> rejected
    const origTopDesc = Object.getOwnPropertyDescriptor(window, 'top');
    Object.defineProperty(window, 'top', { configurable: true, value: {} });
    try {
      const rSubframe = await sendToContent({
        type: 'APPLY_BLIND_FILL',
        fields: { password: 'secret' },
        boundOrigin: window.location.origin,
        expectedOrigin: window.location.origin,
      });
      expect(rSubframe).toBeNull();
      expect(pw.value).toBe('');
    } finally {
      if (origTopDesc) Object.defineProperty(window, 'top', origTopDesc);
    }

    // Matching origin in top frame from this extension -> fills cleanly
    const rMatch = await sendToContent({
      type: 'APPLY_BLIND_FILL',
      fields: { password: 'secret' },
      boundOrigin: window.location.origin,
      expectedOrigin: window.location.origin,
    });
    expect(rMatch).toEqual({ filledFields: ['password'], skippedFields: [] });
    expect(pw.value).toBe('secret');
  });
});

describe('P1-9: Loopback hubUrl enforcement, redirect/credentials guards, desktop message ACL, approve_url & sidebar href', () => {
  it('validates loopback hubUrl in parseSettings, isLocalHubUrl, isSafeLocalHubPageUrl and rejects non-loopback SAVE_CONFIG', async () => {
    expect(isLocalHubUrl('http://127.0.0.1:8765')).toBe(true);
    expect(isLocalHubUrl('http://localhost:8741/')).toBe(true);
    expect(isLocalHubUrl('http://[::1]:8765')).toBe(true);
    for (const bad of [
      'https://127.0.0.1:8765',
      'http://evil.example:8765',
      'http://localhost.evil.example',
      'http://127.0.0.1:8765/path',
      'http://127.0.0.1:99999',
      'javascript:alert(1)',
    ]) {
      expect(isLocalHubUrl(bad)).toBe(false);
      expect(parseSettings({ hubUrl: bad })?.hubUrl).toBe(DEFAULT_SETTINGS.hubUrl);
    }
    expect(isSafeLocalHubPageUrl('http://127.0.0.1:8765/#/vault?pair=abc')).toBe(true);
    expect(isSafeLocalHubPageUrl('https://evil.example/#/vault')).toBe(false);
    expect(isSafeLocalHubPageUrl('javascript:alert(1)')).toBe(false);
    expect(isSafeLocalHubPageUrl('http://user:pass@127.0.0.1:8765/#/vault')).toBe(false);

    const { env } = await setupBackgroundEnv({ ownerToken: 'secret-owner', vaultExtensionToken: 'secret-vault' });
    const badSave = await env.dispatchMessage({ type: 'SAVE_CONFIG', patch: { hubUrl: 'https://evil.example' } });
    expect(badSave.ok).toBe(false);
    expect((env.localStore.context_hub_settings_v1 as Record<string, unknown>).hubUrl).toBe(DEFAULT_SETTINGS.hubUrl);
  });

  it('rejects sender.tab on privileged desktop messages and strips tokens from GET_STATUS for tab senders', async () => {
    const { env } = await setupBackgroundEnv({ ownerToken: 'owner_secret_xyz', vaultExtensionToken: 'vault_secret_xyz' });
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{"ok":true}', { status: 200 })));

    const tabSender: chrome.runtime.MessageSender = {
      id: 'test-ext-id',
      frameId: 0,
      tab: { id: 3, windowId: 1, active: true, incognito: false, url: 'https://evil.example' } as chrome.tabs.Tab,
    };

    for (const msg of [
      { type: 'SAVE_CONFIG', patch: { enabled: false } },
      { type: 'BLOCK_DOMAIN', domain: 'docs.example' },
      { type: 'FLUSH_SPOOL' },
      { type: 'VAULT_PAIR_STATUS' },
      { type: 'VAULT_PAIR_START' },
      { type: 'VAULT_POLL_PENDING_FILL', tabId: 3 },
      { type: 'VAULT_BLIND_FILL', grantToken: 'tok', tabId: 3 },
    ]) {
      const res = await env.dispatchMessage(msg, tabSender);
      expect(res).toEqual({ ok: false, error: 'forbidden' });
    }

    // Tab sender calling GET_STATUS gets stripped tokens
    const tabStatus = await env.dispatchMessage({ type: 'GET_STATUS' }, tabSender);
    expect((tabStatus.settings as Record<string, unknown>).ownerToken).toBe('');
    expect((tabStatus.settings as Record<string, unknown>).vaultExtensionToken).toBe('');

    // Extension popup calling GET_STATUS retains settings
    const popupStatus = await env.dispatchMessage({ type: 'GET_STATUS' });
    expect((popupStatus.settings as Record<string, unknown>).ownerToken).toBe('owner_secret_xyz');
  });

  it('enforces redirect:error, credentials:omit, and loopback-only URLs across VaultPairingStore, VAULT_PAIR_START approve_url, fetchRelated and active-tab telemetry', async () => {
    // 1. VaultPairingStore refuses to store non-loopback / unsafe URLs and passes redirect:error + credentials:omit
    const store = new VaultPairingStore(memoryStorage());
    await store.save({
      pairId: 'p1',
      baseUrl: 'https://evil.example',
      approveUrl: 'https://evil.example/#/vault',
      expiresAt: Date.now() + 60_000,
    });
    expect(await store.load()).toBeNull();
    await store.save({
      pairId: 'p1',
      baseUrl: 'http://127.0.0.1:8765',
      approveUrl: 'javascript:alert(1)',
      expiresAt: Date.now() + 60_000,
    });
    expect(await store.load()).toBeNull();

    await store.save({
      pairId: 'p2',
      baseUrl: 'http://127.0.0.1:8765',
      approveUrl: 'http://127.0.0.1:8765/#/vault?pair=p2',
      expiresAt: Date.now() + 60_000,
    });
    const claimInit: RequestInit[] = [];
    await store.claim({
      onPaired: async () => {},
      fetchFn: (async (_url: string, init?: RequestInit) => {
        if (init) claimInit.push(init);
        return new Response(JSON.stringify({ ok: true, status: 'pending' }), { status: 200 });
      }) as unknown as typeof fetch,
    });
    expect(claimInit[0]).toMatchObject({ redirect: 'error', credentials: 'omit' });

    // 2. VAULT_PAIR_START rejects non-loopback server-returned approve_url and never opens a tab
    const { bg, env } = await setupBackgroundEnv({ vaultExtensionToken: '' });
    vi.stubGlobal(
      'fetch',
      vi.fn(async (_url: string, init?: RequestInit) => {
        expect(init).toMatchObject({ redirect: 'error', credentials: 'omit' });
        return new Response(
          JSON.stringify({ pair_id: 'vp_evil', approve_url: 'https://evil.example/phish' }),
          { status: 200 },
        );
      }),
    );
    const badPair = await env.dispatchMessage({ type: 'VAULT_PAIR_START' });
    expect(badPair.ok).toBe(false);
    expect(env.tabsCreate).not.toHaveBeenCalled();

    // 3. reportActiveTabToHub fails closed on non-loopback hubUrl and sends redirect:error + credentials:omit on loopback
    bg.resetActiveTabStateForTest();
    const activeTabCalls: Array<{ url: string; init?: RequestInit }> = [];
    const activeFetch = (async (url: string, init?: RequestInit) => {
      activeTabCalls.push({ url, init });
      return new Response('{"ok":true}', { status: 200 });
    }) as unknown as typeof fetch;
    await bg.reportActiveTabToHub(
      { ...DEFAULT_SETTINGS, hubUrl: 'https://evil.example', vaultExtensionToken: 'vext_1' },
      { url: 'https://docs.example.org/page', title: 'Docs' },
      activeFetch,
      { bypassCooldown: true },
    );
    expect(activeTabCalls).toHaveLength(0);
    await bg.reportActiveTabToHub(
      { ...DEFAULT_SETTINGS, hubUrl: 'http://127.0.0.1:8765', vaultExtensionToken: 'vext_1' },
      { url: 'https://docs.example.org/page', title: 'Docs' },
      activeFetch,
      { bypassCooldown: true },
    );
    expect(activeTabCalls).toHaveLength(1);
    expect(activeTabCalls[0].url).toBe('http://127.0.0.1:8765/api/v2/browser/active-tab');
    expect(activeTabCalls[0].init).toMatchObject({ redirect: 'error', credentials: 'omit' });

    // 4. GET_RELATED passes redirect:error + credentials:omit
    env.localStore.context_hub_settings_v1 = { ...DEFAULT_SETTINGS, sidebarEnabled: true, vaultExtensionToken: 'test-pair' };
    const relCalls: Array<{ url: string; init?: RequestInit }> = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init?: RequestInit) => {
        relCalls.push({ url, init });
        return new Response(JSON.stringify({ items: [] }), { status: 200 });
      }),
    );
    const relTabSender: chrome.runtime.MessageSender = {
      id: 'test-ext-id',
      frameId: 0,
      url: 'https://docs.example.org/spec',
      tab: { id: 12, windowId: 1, active: true, incognito: false, url: 'https://docs.example.org/spec' } as chrome.tabs.Tab,
    };
    await env.dispatchMessage({ type: 'GET_RELATED', url: 'https://docs.example.org/spec' }, relTabSender);
    expect(relCalls.length).toBeGreaterThanOrEqual(2);
    for (const c of relCalls) {
      expect(c.init).toMatchObject({ redirect: 'error', credentials: 'omit' });
    }
  });

  it('sanitizes sidebar <a href> in content.ts if hubUrl is non-loopback or javascript:', async () => {
    const { mountSidebar } = await import('../src/content');
    for (const badHub of ['javascript:alert(1)', 'https://evil.example', 'data:text/html,evil']) {
      mountSidebar(
        [{ id: 'it-1', title: 'Related Note', episode_id: 'ep-1', source: 'notes' }],
        badHub,
      );
      const host = document.getElementById('context-hub-contextual-sidebar-host');
      expect(host).not.toBeNull();
      const links = Array.from(host!.shadowRoot!.querySelectorAll('a'));
      expect(links.length).toBeGreaterThanOrEqual(2);
      for (const a of links) {
        expect(a.href.startsWith('http://127.0.0.1:8765')).toBe(true);
        expect(a.href).not.toContain('javascript:');
        expect(a.href).not.toContain('evil.example');
      }
      host!.remove();
    }
  });
});

describe('P1-19 + P2 #12: Blind-fill hidden-field traps, wrong-input guards, and <select> validation', () => {
  it('blocks the exact PoC and every isolated CSS/DOM/rect hidden trap', () => {
    document.body.innerHTML = `
      <form>
        <input type="text" placeholder="Password" id="poc_text" style="opacity:0.001;width:0;height:0;position:fixed;left:-9999px;" />
        <input type="password" placeholder="Password" id="poc_pw" style="opacity:0.001;width:0;height:0;position:fixed;left:-9999px;" />
        <input type="password" id="trap_opacity" style="opacity:0.001" />
        <input type="password" id="trap_collapse" style="visibility:collapse" />
        <input type="password" id="trap_cv" style="content-visibility:hidden" />
        <div inert><input type="password" id="trap_inert" /></div>
        <details><input type="password" id="trap_details" /></details>
        <input type="password" id="trap_zero_wh" style="width:0;height:0" />
        <input type="password" id="trap_offscreen" style="position:fixed;left:-9999px" />
        <input type="password" id="trap_clip_path" style="clip-path:inset(100%)" />
        <input type="password" id="trap_clip_inset50" style="clip-path:inset(50%)" />
        <input type="password" id="trap_clip_inset50_0" style="clip-path:inset(50% 0)" />
        <input type="password" id="trap_clip_inset0_50" style="clip-path:inset(0 50%)" />
        <input type="password" id="trap_clip_inset60_40" style="clip-path:inset(60% 0 40% 0)" />
        <input type="password" id="trap_clip_inset_lr" style="clip-path:inset(0 30% 0 70% round 4px)" />
        <input type="password" id="trap_clip_rect" style="clip:rect(0px, 0px, 0px, 0px)" />
        <input type="password" id="trap_scale" style="transform:scale(0)" />
        <input type="password" id="trap_rect_zero" />
        <input type="password" id="trap_rect_offscreen" />
      </form>
    `;
    const rectZero = document.getElementById('trap_rect_zero') as HTMLInputElement;
    rectZero.getBoundingClientRect = () =>
      ({ width: 0, height: 0, top: 20, left: 20, right: 20, bottom: 20, x: 20, y: 20, toJSON: () => ({}) }) as DOMRect;
    const rectOff = document.getElementById('trap_rect_offscreen') as HTMLInputElement;
    rectOff.getBoundingClientRect = () =>
      ({ width: 120, height: 24, top: 10, left: -500, right: -380, bottom: 34, x: -500, y: 10, toJSON: () => ({}) }) as DOMRect;

    const res = fillFieldsInDocument(document, { password: 'TopSecretPassword1!' });
    expect(res.filledFields).toEqual([]);
    expect(res.skippedFields).toEqual(['password']);
    for (const input of Array.from(document.querySelectorAll('input'))) {
      expect(input.value).toBe('');
    }

    // Benign partial clip-path (<50% inset) remains fillable
    document.body.innerHTML = `<input type="password" id="benign_clip" style="clip-path:inset(10%)" />`;
    const okClip = fillFieldsInDocument(document, { password: 'VisiblePass!' });
    expect(okClip.filledFields).toEqual(['password']);
    expect((document.getElementById('benign_clip') as HTMLInputElement).value).toBe('VisiblePass!');
  });

  it('traverses all the way through documentElement and allows open <details>', () => {
    document.body.innerHTML = `<details open><input type="password" id="open_pw" autocomplete="current-password" /></details>`;
    document.documentElement.style.opacity = '0.05';
    const hiddenRoot = fillFieldsInDocument(document, { password: 'secret' });
    expect(hiddenRoot.filledFields).toEqual([]);
    expect((document.getElementById('open_pw') as HTMLInputElement).value).toBe('');

    document.documentElement.style.opacity = '';
    const visibleOpen = fillFieldsInDocument(document, { password: 'secret' });
    expect(visibleOpen.filledFields).toEqual(['password']);
    expect((document.getElementById('open_pw') as HTMLInputElement).value).toBe('secret');
  });

  it('refuses wrong control types for password/cvv/card_number and skips cc-csc/PIN password inputs', () => {
    document.body.innerHTML = `
      <form>
        <input type="text" placeholder="Password" id="txt_pw" />
        <input type="search" name="password" placeholder="Search password" id="search_pw" />
        <textarea name="password" id="ta_pw"></textarea>
        <input type="search" name="card_number" placeholder="Search card number" id="search_card" />
        <textarea name="cvv" id="ta_cvv"></textarea>
        <input type="password" autocomplete="cc-csc" id="pin_cvv" />
        <input type="password" placeholder="Enter PIN" id="pin_box" />
      </form>
    `;
    const res = fillFieldsInDocument(document, {
      password: 'MyLoginPass!',
      card_number: '4242424242424242',
    });
    expect(res.filledFields).toEqual([]);
    expect(res.skippedFields).toEqual(expect.arrayContaining(['password', 'card_number']));
    expect((document.getElementById('txt_pw') as HTMLInputElement).value).toBe('');
    expect((document.getElementById('search_pw') as HTMLInputElement).value).toBe('');
    expect((document.getElementById('ta_pw') as HTMLTextAreaElement).value).toBe('');
    expect((document.getElementById('search_card') as HTMLInputElement).value).toBe('');
    expect((document.getElementById('pin_cvv') as HTMLInputElement).value).toBe('');
    expect((document.getElementById('pin_box') as HTMLInputElement).value).toBe('');

    // Adding a real password input lets password fill it while skipping cc-csc
    const realPw = document.createElement('input');
    realPw.type = 'password';
    realPw.id = 'real_pw';
    realPw.setAttribute('autocomplete', 'current-password');
    document.querySelector('form')!.appendChild(realPw);

    const res2 = fillFieldsInDocument(document, { password: 'MyLoginPass!', cvv: '888' });
    expect(res2.filledFields).toEqual(expect.arrayContaining(['password', 'cvv']));
    expect(realPw.value).toBe('MyLoginPass!');
    expect((document.getElementById('pin_cvv') as HTMLInputElement).value).toBe('888');
  });

  it('P2 #12: verifies <select> option match before reporting filledFields and handles normalized month/year options', () => {
    document.body.innerHTML = `
      <form>
        <select name="country" id="sel_country">
          <option value="US">United States</option>
          <option value="CA">Canada</option>
        </select>
        <select autocomplete="cc-exp-month" id="sel_month">
          <option value="7">07</option>
          <option value="8">08</option>
        </select>
        <select autocomplete="cc-exp-year" id="sel_year">
          <option value="28">2028</option>
          <option value="29">2029</option>
        </select>
      </form>
    `;
    const res = fillFieldsInDocument(document, {
      country: 'ZZ',
      expiry_month: '08',
      expiry_year: '2029',
    });
    const selCountry = document.getElementById('sel_country') as HTMLSelectElement;
    const selMonth = document.getElementById('sel_month') as HTMLSelectElement;
    const selYear = document.getElementById('sel_year') as HTMLSelectElement;

    // Unmatched country MUST NOT be reported in filledFields and MUST NOT blank out selectedIndex
    expect(res.filledFields).not.toContain('country');
    expect(res.skippedFields).toContain('country');
    expect(selCountry.selectedIndex).toBe(0);

    // Normalized month ("08" -> "8") and year ("2029" -> "29") fill accurately
    expect(res.filledFields).toEqual(expect.arrayContaining(['expiry_month', 'expiry_year']));
    expect(selMonth.value).toBe('8');
    expect(selMonth.selectedIndex).toBe(1);
    expect(selYear.value).toBe('29');
    expect(selYear.selectedIndex).toBe(1);
  });
});

describe('P1-20: MV3 Service Worker cold-wake capture signal restoration', () => {
  it('restores live idle state and filters incognito windows on handleWindowFocusChanged', async () => {
    const { bg, env } = await setupBackgroundEnv({ vaultExtensionToken: 'vext_tok' });
    const normalTab = { id: 11, windowId: 5, active: true, incognito: false, url: 'https://docs.example.org/a' };
    env.tabsQuery.mockResolvedValue([normalTab]);
    env.windowsGet.mockResolvedValueOnce({ id: 5, focused: true, incognito: false });
    env.idleQueryState.mockResolvedValueOnce('active');

    await bg.handleWindowFocusChanged(5);
    expect(env.idleQueryState).toHaveBeenCalledWith(60);
    expect(env.tabsSendMessage).toHaveBeenCalledWith(11, {
      type: 'SIGNAL_STATE',
      windowFocused: true,
      userActive: true,
    });

    // Incognito window focus MUST NOT mark windowFocused=true or report active tab
    env.tabsSendMessage.mockClear();
    env.tabsQuery.mockClear();
    env.tabsQuery.mockResolvedValue([normalTab]);
    env.windowsGet.mockResolvedValueOnce({ id: 99, focused: true, incognito: true });
    env.idleQueryState.mockResolvedValueOnce('active');
    await bg.handleWindowFocusChanged(99);
    expect(env.tabsSendMessage).toHaveBeenCalledWith(11, {
      type: 'SIGNAL_STATE',
      windowFocused: false,
      userActive: true,
    });

    // Fail-closed when chrome.windows.get returns null or rejects (e.g. inaccessible incognito or closed window)
    for (const setupFail of [
      () => env.windowsGet.mockResolvedValueOnce(null as unknown as { id: number; focused: boolean; incognito: boolean }),
      () => env.windowsGet.mockRejectedValueOnce(new Error('No window with id')),
    ]) {
      env.tabsSendMessage.mockClear();
      env.tabsQuery.mockResolvedValue([normalTab]);
      setupFail();
      env.idleQueryState.mockResolvedValueOnce('active');
      await bg.handleWindowFocusChanged(101);
      expect(env.tabsSendMessage).toHaveBeenCalledWith(11, {
        type: 'SIGNAL_STATE',
        windowFocused: false,
        userActive: true,
      });
    }
  });

  it('restores live focused window on handleIdleStateChanged after cold wake', async () => {
    const { bg, env } = await setupBackgroundEnv();
    const normalTab = { id: 22, windowId: 7, active: true, incognito: false, url: 'https://docs.example.org/b' };
    env.tabsQuery.mockResolvedValue([normalTab]);
    env.windowsGetLastFocused.mockResolvedValueOnce({ id: 7, focused: true, incognito: false });

    await bg.handleIdleStateChanged('active');
    expect(env.windowsGetLastFocused).toHaveBeenCalled();
    expect(env.tabsSendMessage).toHaveBeenCalledWith(22, {
      type: 'SIGNAL_STATE',
      windowFocused: true,
      userActive: true,
    });

    // Incognito focused window stays unfocused for normal tabs
    env.tabsSendMessage.mockClear();
    env.windowsGetLastFocused.mockResolvedValueOnce({ id: 8, focused: true, incognito: true });
    await bg.handleIdleStateChanged('active');
    expect(env.tabsSendMessage).toHaveBeenCalledWith(22, {
      type: 'SIGNAL_STATE',
      windowFocused: false,
      userActive: true,
    });
  });
});

describe('P1-21 & P3 #15c: Active selection clip guards, badge accuracy, and context menu patterns', () => {
  it('blocks inline secrets in desktop fallback clip, avoids false green badge when spooled offline, and registers documentUrlPatterns on CLIP menu', async () => {
    const { bg, env } = await setupBackgroundEnv();
    // P3 #15c: verify CONTEXT_MENU_CLIP_ID includes documentUrlPatterns
    env.onInstalledListeners[0]?.();
    await new Promise((r) => setTimeout(r, 0));
    expect(env.contextMenusCreate).toHaveBeenCalledWith(
      expect.objectContaining({
        id: 'raw-memory-clip-selection',
        documentUrlPatterns: ['http://*/*', 'https://*/*'],
      }),
      expect.any(Function),
    );

    const tab = {
      id: 50,
      windowId: 1,
      active: true,
      incognito: false,
      url: 'https://docs.example.org/guide',
      title: 'Guide',
    } as chrome.tabs.Tab;
    env.tabsSendMessage.mockRejectedValue(new Error('no content script'));

    // Inline secret in fallback selection -> rejected, red `!` badge, zero fetch
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    await bg.handleActiveSelectionClipCommand(tab, 'Use key sk-proj-abcdefghijklmnopqrstuvwxyz123456 here');
    expect(fetchMock).not.toHaveBeenCalled();
    expect(env.badgeText).toHaveBeenCalledWith({ tabId: 50, text: '!' });

    // Offline fallback -> spooled locally, NO false green `✓` badge
    env.badgeText.mockClear();
    vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('ECONNREFUSED'); }));
    await bg.handleActiveSelectionClipCommand(tab, 'Safe highlighted technical note for local spool');
    expect(env.badgeText).not.toHaveBeenCalledWith({ tabId: 50, text: '✓' });

    // Online confirmed delivery -> green `✓` badge
    env.badgeText.mockClear();
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response(JSON.stringify({ created: 1, existing: 0 }), { status: 201 })),
    );
    await bg.handleActiveSelectionClipCommand(tab, 'Safe highlighted technical note delivered online');
    expect(env.badgeText).toHaveBeenCalledWith({ tabId: 50, text: '✓' });
    await new Promise((r) => setTimeout(r, 10));
  });
});

describe('P2 #8, #10, #11: Spool binary-split withdraw race, delayed revokeObjectURL, and malformed feed URLs', () => {
  it('P2 #8: preserves needsReceipt for clipA when withdraw runs during recursive binary split after deleted_skipped', async () => {
    const { revokeEventFromHub } = await import('../src/background');
    const spool = new EventSpool(memoryStorage(), 10);
    const makeEv = (id: string): BrowserRawEvent => ({
      source: 'browser',
      kind: 'excerpt',
      t_start: 100,
      t_end: 100,
      actor: 'self',
      content: { title: id, url: `https://example.org/${id}`, url_norm: `https://example.org/${id}`, text: id },
      context: { dwell_ms: 0, scroll_depth: 0, curation_tier: 'pinned', word_count: 1, capture_seq: 1 },
      provenance: { connector: 'browser-mv3', source_id: id, locator: `https://example.org/${id}` },
    });
    const itemB = makeEv('mv3:itemB');
    const clipA = makeEv('mv3:clipA');
    await spool.enqueueMany([itemB, clipA]);

    let itemBInFlight!: () => void;
    let releaseItemB!: () => void;
    const itemBStarted = new Promise<void>((resolve) => { itemBInFlight = resolve; });
    const itemBGate = new Promise<void>((resolve) => { releaseItemB = resolve; });

    let callNum = 0;
    const flushing = spool.flush(async (batch) => {
      callNum += 1;
      if (callNum === 1) {
        // First batch [itemB, clipA]: Hub persists clipA and returns deleted_skipped for itemB -> 'deleted'
        expect(batch.map((e) => e.provenance.source_id)).toEqual(['mv3:itemB', 'mv3:clipA']);
        return 'deleted';
      }
      if (batch.length === 1 && batch[0].provenance.source_id === 'mv3:itemB') {
        // Recursive child deliver([itemB]) is now in flight
        itemBInFlight();
        await itemBGate;
        return 'deleted';
      }
      return true;
    });

    await itemBStarted;

    // While deliver([itemB]) is in flight, revokeEventFromHub(clipA) runs while Hub /revoke is unreachable
    const revokeRes = await revokeEventFromHub({
      settings: DEFAULT_SETTINGS,
      spool,
      sourceId: 'mv3:clipA',
      fetchFn: async () => {
        throw new Error('ECONNREFUSED');
      },
    });

    // MUST NOT falsely report { ok: true, deleted: true, revokedOnHub: false } because clipA may already be on Hub!
    expect(revokeRes.ok).toBe(false);
    expect(revokeRes.deleted).toBe(false);
    expect(revokeRes.removedFromSpool).toBe(true);
    expect(revokeRes.revokedOnHub).toBe(false);

    releaseItemB();
    await flushing;
  });

  it('P2 #10: visible-chat popup delays URL.revokeObjectURL instead of revoking synchronously after click', async () => {
    vi.useFakeTimers();
    vi.resetModules();
    document.body.innerHTML = `
      <div id="visibleChat" hidden>
        <p id="visibleStatus" tabindex="-1"></p>
        <button id="visibleCancel" hidden></button>
        <button id="visibleRead"></button>
        <button id="visibleSave" hidden></button>
      </div>
    `;
    const tab = { id: 12, url: 'https://chatgpt.com/c/conv-1', active: true, status: 'complete', incognito: false, windowId: 1 };
    const revokeSpy = vi.fn();
    const createObjSpy = vi.fn(() => 'blob:https://chrome-extension/mock-1');
    const origCreateObjectURL = URL.createObjectURL;
    const origRevokeObjectURL = URL.revokeObjectURL;
    URL.createObjectURL = createObjSpy;
    URL.revokeObjectURL = revokeSpy;
    vi.stubGlobal('crypto', {
      subtle: {
        digest: vi.fn(async () => new Uint8Array([1, 2, 3, 4]).buffer),
      },
    });
    vi.spyOn(document, 'hasFocus').mockReturnValue(true);
    vi.stubGlobal('chrome', {
      runtime: { onMessage: { addListener: vi.fn() } },
      tabs: {
        query: vi.fn(async () => [tab]),
        sendMessage: vi.fn(async () => ({
          documentKey: 'doc-1',
          page: {
            provider: 'chatgpt',
            session: 'conv-1',
            title: 'Test Chat',
            turns: [{ role: 'user', text: 'Hello' }],
          },
        })),
      },
      storage: {
        local: { get: async () => ({ context_hub_settings_v1: { enabled: true } }) },
        onChanged: { addListener: vi.fn() },
      },
    });
    const clickHandlers = new Map<string, (ev: Event) => void>();
    const origAdd = HTMLButtonElement.prototype.addEventListener;
    vi.spyOn(HTMLButtonElement.prototype, 'addEventListener').mockImplementation(function (
      this: HTMLButtonElement,
      type: string,
      listener: EventListenerOrEventListenerObject,
      opts?: boolean | AddEventListenerOptions,
    ) {
      if (type === 'click' && typeof listener === 'function') {
        clickHandlers.set(this.id, listener as (ev: Event) => void);
      }
      return origAdd.call(this, type, listener, opts);
    });
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});

    try {
      await import('../src/visible-chat/popup');
      await vi.advanceTimersByTimeAsync(10);

      // Preview then Save
      clickHandlers.get('visibleRead')!({ isTrusted: true, detail: 1 } as unknown as Event);
      await vi.advanceTimersByTimeAsync(10);
      clickHandlers.get('visibleSave')!({ isTrusted: true, detail: 1 } as unknown as Event);
      await vi.advanceTimersByTimeAsync(10);

      expect(createObjSpy).toHaveBeenCalledTimes(1);
      // MUST NOT have revoked synchronously right after anchor.click()
      expect(revokeSpy).not.toHaveBeenCalled();

      // Revokes cleanly after timeout
      await vi.advanceTimersByTimeAsync(60_000);
      expect(revokeSpy).toHaveBeenCalledWith('blob:https://chrome-extension/mock-1');
    } finally {
      URL.createObjectURL = origCreateObjectURL;
      URL.revokeObjectURL = origRevokeObjectURL;
    }
  });

  it('P2 #11: feedSite and feedAllowed handle malformed URLs without throwing or wedging EventSpool.flush()', async () => {
    const profile: FeedRecipe = {
      schema: 1,
      name: 'demo',
      hosts: ['stream.example'],
      routes: ['/home', '/post/:id'],
      exclude: [],
      root: 'main',
      card: 'article',
      text: 'p',
      author: 'h2',
      permalink: '/post/:id',
      controls: {},
    };
    expect(feedSite('not a url', [profile])).toBeUndefined();
    expect(feedSite('', [profile])).toBeUndefined();
    expect(feedAllowed('not a url', profile)).toBe(false);
    expect(feedAllowed(':::bad', profile)).toBe(false);

    // Malformed ev.context.item_url in a spooled content_note must NOT throw during spool.flush()
    vi.stubGlobal('__BROWSER_FEED_PROFILES__', [profile]);
    vi.resetModules();
    const freshObs = await import('../src/observations');
    const spool = new EventSpool(memoryStorage(), 10);
    const badNote: BrowserRawEvent = {
      source: 'browser',
      kind: 'content_note',
      t_start: 10,
      t_end: 10,
      actor: 'self',
      content: { title: '', url: 'https://stream.example/home', url_norm: 'https://stream.example/home', text: 'note' },
      context: {
        dwell_ms: 0,
        scroll_depth: 0,
        curation_tier: 'pinned',
        word_count: 1,
        action: 'note',
        action_source: 'extension_command',
        note_target: 'post',
        item_url: ':::malformed-url:::',
      },
      provenance: { connector: 'browser-mv3', source_id: 'mv3:badnote', locator: 'https://stream.example/home' },
      privacy: { tier: 'local_only' },
    };
    const goodPage: BrowserRawEvent = {
      source: 'browser',
      kind: 'page_read',
      t_start: 20,
      t_end: 60_000,
      actor: 'self',
      content: { title: 'Good', url: 'https://docs.example.org/ok', url_norm: 'https://docs.example.org/ok', text: 'body' },
      context: { dwell_ms: 60_000, scroll_depth: 0.5, curation_tier: 'raw', word_count: 1 },
      provenance: { connector: 'browser-mv3', source_id: 'mv3:goodpage', locator: 'https://docs.example.org/ok' },
    };
    await spool.enqueueMany([badNote, goodPage]);

    const delivered: string[] = [];
    const settings = { ...DEFAULT_SETTINGS, enabled: true, trackFeed: true };
    const result = await spool.flush(
      async (batch) => {
        delivered.push(...batch.map((e) => e.provenance.source_id));
        return true;
      },
      25,
      (ev) => freshObs.mayDeliver(ev, settings),
    );
    expect(delivered).toEqual(['mv3:goodpage']);
    expect(result).toEqual({ sent: 1, remaining: 1 });
    // Also ensure static mayDeliver import is exercised cleanly
    expect(mayDeliver(goodPage, settings)).toBe(true);
  });
});

describe('Round 2 P1-10: Desktop vs Store content entry isolation', () => {
  it('blocks every AI_HOSTS domain via generic isDomainBlocked without importing ai_sites in content.ts', async () => {
    const { AI_HOSTS } = await import('../src/ai_routes');
    const { isDomainBlocked } = await import('../src/sanitizer');
    for (const hosts of Object.values(AI_HOSTS)) {
      for (const host of hosts) {
        expect(isDomainBlocked(`https://${host}/c/sample`, []), host).toBe(true);
      }
    }
  });

  it('content_desktop.ts handles AI pages with AI_HISTORY_READ passthrough, APPLY_BLIND_FILL checks, and no generic reading init', async () => {
    vi.resetModules();
    const origHref = window.location.href;
    const listeners: Array<(msg: Record<string, unknown>, sender: unknown, sendResponse: (r: unknown) => void) => boolean> = [];
    const sendMessage = vi.fn(async () => ({
      settings: { ...DEFAULT_SETTINGS, enabled: true, aiSites: ['chatgpt'] },
      historyManaged: false,
      incognito: false,
    }));
    vi.stubGlobal('chrome', {
      runtime: {
        id: 'test-ext-id',
        onMessage: { addListener: (fn: (msg: Record<string, unknown>, sender: unknown, sendResponse: (r: unknown) => void) => boolean) => listeners.push(fn) },
        sendMessage,
      },
      storage: { onChanged: { addListener: vi.fn() } },
      extension: { inIncognitoContext: false },
    });
    const origLocation = Object.getOwnPropertyDescriptor(window, 'location');
    Object.defineProperty(window, 'location', {
      configurable: true,
      value: new URL('https://chatgpt.com/c/demo-thread'),
    });
    try {
      await import('../src/content_desktop');
      expect(listeners.length).toBeGreaterThanOrEqual(1);
      // AI_HISTORY_READ must fall through (return false) to the dedicated history listener.
      expect(listeners[0]({ type: 'AI_HISTORY_READ' }, { id: 'test-ext-id' }, () => {})).toBe(false);
      const reply = vi.fn();
      expect(listeners[0]({ type: 'READ_VISIBLE_CHAT_ONCE' }, { id: 'test-ext-id' }, reply)).toBe(false);
      expect(reply).not.toHaveBeenCalled();

      // Non-AI capture commands must be rejected with ai_conversation.
      const noteReply = await new Promise<unknown>(resolve =>
        listeners[0]({ type: 'CAPTURE_NOW' }, { id: 'test-ext-id' }, resolve),
      );
      expect(noteReply).toEqual({ ok: false, reason: 'ai_conversation' });

      // APPLY_BLIND_FILL enforces origin binding on AI sites too.
      const badFill = await new Promise<unknown>(resolve =>
        listeners[0]({ type: 'APPLY_BLIND_FILL', boundOrigin: 'https://other.invalid', fields: {} }, { id: 'test-ext-id' }, resolve),
      );
      expect(badFill).toBeNull();
    } finally {
      if (origLocation) Object.defineProperty(window, 'location', origLocation);
      else window.history.replaceState({}, '', origHref);
    }
  });
});
