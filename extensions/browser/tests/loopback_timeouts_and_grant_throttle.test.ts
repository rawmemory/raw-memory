import { afterEach, describe, expect, it, vi } from 'vitest';
import type { KeyValueStorage } from '../src/spool';
import { DEFAULT_SETTINGS } from '../src/types';
import { VAULT_PAIR_CLAIM_TIMEOUT_MS, VaultPairingStore } from '../src/vault_pairing';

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

function stalledFetchPromise(signal?: AbortSignal | null): Promise<Response> {
  return new Promise<Response>((_resolve, reject) => {
    const abortErr = () =>
      signal?.reason ?? new DOMException('The operation was aborted due to timeout', 'TimeoutError');
    if (signal?.aborted) {
      reject(abortErr());
      return;
    }
    signal?.addEventListener('abort', () => reject(abortErr()), { once: true });
  });
}

type OnMessageListener = (
  msg: Record<string, unknown>,
  sender: chrome.runtime.MessageSender,
  sendResponse: (res: unknown) => void,
) => boolean | void;

type OnUpdatedListener = (
  tabId: number,
  changeInfo: chrome.tabs.TabChangeInfo,
  tab: chrome.tabs.Tab,
) => void;

async function setupBackgroundEnv(initialSettings: Record<string, unknown> = {}) {
  vi.resetModules();
  const localStore: Record<string, unknown> = {
    context_hub_settings_v1: { ...DEFAULT_SETTINGS, ...initialSettings },
  };
  const sessionStore: Record<string, unknown> = {};
  const onMessageListeners: OnMessageListener[] = [];
  const onUpdatedListeners: OnUpdatedListener[] = [];
  const onAlarmListeners: Array<(alarm: chrome.alarms.Alarm) => void> = [];
  const tabsGet = vi.fn();
  const tabsSendMessage = vi.fn(async () => ({ filledFields: ['password'], skippedFields: [] }));
  const tabsCreate = vi.fn(async () => ({}));
  const tabsQuery = vi.fn(async () => [] as Array<Partial<chrome.tabs.Tab>>);
  const windowsGet = vi.fn(async (id: number) => ({ id, focused: true, incognito: false }));
  const windowsGetLastFocused = vi.fn(async () => ({ id: 1, focused: true, incognito: false }));
  const idleQueryState = vi.fn(async () => 'active' as chrome.idle.IdleState);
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
      onAlarm: { addListener: (fn: (alarm: chrome.alarms.Alarm) => void) => onAlarmListeners.push(fn) },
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
      onUpdated: { addListener: (fn: OnUpdatedListener) => onUpdatedListeners.push(fn) },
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
      onUpdatedListeners,
      onAlarmListeners,
      tabsGet,
      tabsSendMessage,
      tabsCreate,
      dispatchMessage,
    },
  };
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

describe('Wave 3O-3: Bounded AbortSignal.timeout on all 7 loopback fetch sites', () => {
  it('1. GET_RELATED (fetchRelated) passes AbortSignal.timeout and fails cleanly when /api/v2/related stalls', async () => {
    const { env } = await setupBackgroundEnv({ enabled: true, sidebarEnabled: true, vaultExtensionToken: 'test-pair' });
    const origTimeout = AbortSignal.timeout.bind(AbortSignal);
    const timeoutCalls: number[] = [];
    vi.spyOn(AbortSignal, 'timeout').mockImplementation((ms: number) => {
      timeoutCalls.push(ms);
      return origTimeout(20);
    });

    const seenSignals: Array<AbortSignal | null | undefined> = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init?: RequestInit) => {
        if (url.endsWith('/api/v2/health')) {
          return new Response(JSON.stringify({ ok: true }), { status: 200 });
        }
        seenSignals.push(init?.signal);
        expect(init?.signal).toBeInstanceOf(AbortSignal);
        expect(init?.signal?.aborted).toBe(false);
        return stalledFetchPromise(init?.signal);
      }),
    );

    const tabSender: chrome.runtime.MessageSender = {
      id: 'test-ext-id',
      frameId: 0,
      url: 'https://docs.example.org/spec',
      tab: { id: 12, windowId: 1, active: true, incognito: false, url: 'https://docs.example.org/spec' } as chrome.tabs.Tab,
    };
    const res = await env.dispatchMessage({ type: 'GET_RELATED', url: 'https://docs.example.org/spec' }, tabSender);
    expect(res).toEqual({ items: [], hubOnline: false });
    expect(seenSignals).toHaveLength(1);
    expect(seenSignals[0]?.aborted).toBe(true);
    // Health check uses 2500ms, related query uses bounded 5000ms
    expect(timeoutCalls).toContain(5_000);
  });

  it('2 & 3. grants/pull and grants/receipt pass fresh AbortSignals and fall back from stalled :8765 to :8741', async () => {
    const { bg, env } = await setupBackgroundEnv({ vaultExtensionToken: 'vext_tok_1' });
    env.tabsGet.mockResolvedValue({
      id: 42,
      url: 'https://bank.example/login',
      active: true,
      incognito: false,
    });

    const origTimeout = AbortSignal.timeout.bind(AbortSignal);
    const timeoutCalls: number[] = [];
    vi.spyOn(AbortSignal, 'timeout').mockImplementation((ms: number) => {
      timeoutCalls.push(ms);
      return origTimeout(20);
    });

    const fetchRecords: Array<{ url: string; signal?: AbortSignal | null; abortedAtCall: boolean }> = [];
    let receiptAborted!: Promise<void>;
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string, init?: RequestInit) => {
        const signal = init?.signal;
        fetchRecords.push({ url, signal, abortedAtCall: Boolean(signal?.aborted) });
        if (url === 'http://127.0.0.1:8765/api/vault/grants/pull') {
          return stalledFetchPromise(signal);
        }
        if (url === 'http://127.0.0.1:8741/api/vault/grants/pull') {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                ok: true,
                has_pending: true,
                grant_id: 'g_fallback_1',
                bound_origin: 'https://bank.example',
                fields: { password: 'secret' },
              }),
              { status: 200 },
            ),
          );
        }
        if (url === 'http://127.0.0.1:8741/api/vault/grants/receipt') {
          // Receipt stalls too — must abort cleanly without unhandled rejection
          receiptAborted = new Promise<void>((resolve) => {
            signal?.addEventListener('abort', () => resolve(), { once: true });
          });
          return stalledFetchPromise(signal);
        }
        throw new Error(`Unexpected URL: ${url}`);
      }),
    );

    const res = await bg.pollAndApplyPendingBlindFill(42, 'https://bank.example/login');
    expect(res).toMatchObject({
      ok: true,
      hasPending: true,
      boundOrigin: 'https://bank.example',
      filledFields: ['password'],
    });

    // Verify :8765 stalled/aborted, then :8741 received a FRESH non-aborted signal, then receipt got a FRESH signal
    expect(fetchRecords.map((r) => r.url)).toEqual([
      'http://127.0.0.1:8765/api/vault/grants/pull',
      'http://127.0.0.1:8741/api/vault/grants/pull',
      'http://127.0.0.1:8741/api/vault/grants/receipt',
    ]);
    for (const rec of fetchRecords) {
      expect(rec.signal).toBeInstanceOf(AbortSignal);
      expect(rec.abortedAtCall).toBe(false);
    }
    expect(fetchRecords[0].signal).not.toBe(fetchRecords[1].signal);
    expect(fetchRecords[0].signal?.aborted).toBe(true);
    await receiptAborted;
    expect(fetchRecords[2].signal?.aborted).toBe(true);
    expect(timeoutCalls.filter((ms) => ms === 3_000)).toHaveLength(3);
  });

  it('4. VAULT_PAIR_STATUS passes AbortSignal.timeout and falls back from stalled :8765 to :8741', async () => {
    const { env } = await setupBackgroundEnv({ vaultExtensionToken: 'vext_tok_1' });
    const origTimeout = AbortSignal.timeout.bind(AbortSignal);
    const timeoutCalls: number[] = [];
    vi.spyOn(AbortSignal, 'timeout').mockImplementation((ms: number) => {
      timeoutCalls.push(ms);
      return origTimeout(20);
    });

    const calledUrls: Array<{ url: string; signal?: AbortSignal | null; abortedAtCall: boolean }> = [];
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string, init?: RequestInit) => {
        calledUrls.push({ url, signal: init?.signal, abortedAtCall: Boolean(init?.signal?.aborted) });
        if (url === 'http://127.0.0.1:8765/api/vault/extension/pair/status') {
          return stalledFetchPromise(init?.signal);
        }
        return Promise.resolve(
          new Response(JSON.stringify({ paired: true, matched_origin: true, token_valid: true }), { status: 200 }),
        );
      }),
    );

    const res = await env.dispatchMessage({ type: 'VAULT_PAIR_STATUS' });
    expect(res).toEqual({ online: true, paired: true, pending: false });
    expect(calledUrls.map((c) => c.url)).toEqual([
      'http://127.0.0.1:8765/api/vault/extension/pair/status',
      'http://127.0.0.1:8741/api/vault/extension/pair/status',
    ]);
    expect(calledUrls[0].signal).toBeInstanceOf(AbortSignal);
    expect(calledUrls[0].signal?.aborted).toBe(true);
    expect(calledUrls[1].signal).toBeInstanceOf(AbortSignal);
    expect(calledUrls[1].abortedAtCall).toBe(false);
    expect(calledUrls[0].signal).not.toBe(calledUrls[1].signal);
    expect(timeoutCalls).toEqual([3_000, 3_000]);
  });

  it('5. VAULT_PAIR_START passes AbortSignal.timeout and falls back from stalled :8765 to :8741', async () => {
    const { env } = await setupBackgroundEnv({ vaultExtensionToken: '' });
    const origTimeout = AbortSignal.timeout.bind(AbortSignal);
    const timeoutCalls: number[] = [];
    vi.spyOn(AbortSignal, 'timeout').mockImplementation((ms: number) => {
      timeoutCalls.push(ms);
      return origTimeout(20);
    });

    const calledUrls: Array<{ url: string; signal?: AbortSignal | null; abortedAtCall: boolean }> = [];
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string, init?: RequestInit) => {
        calledUrls.push({ url, signal: init?.signal, abortedAtCall: Boolean(init?.signal?.aborted) });
        if (url === 'http://127.0.0.1:8765/api/vault/extension/pair/start') {
          return stalledFetchPromise(init?.signal);
        }
        return Promise.resolve(
          new Response(
            JSON.stringify({ pair_id: 'vp_8741', approve_url: 'http://127.0.0.1:8741/#/vault?pair=vp_8741' }),
            { status: 200 },
          ),
        );
      }),
    );

    const res = await env.dispatchMessage({ type: 'VAULT_PAIR_START' });
    expect(res).toEqual({
      ok: true,
      pairId: 'vp_8741',
      approveUrl: 'http://127.0.0.1:8741/#/vault?pair=vp_8741',
    });
    expect(calledUrls.map((c) => c.url)).toEqual([
      'http://127.0.0.1:8765/api/vault/extension/pair/start',
      'http://127.0.0.1:8741/api/vault/extension/pair/start',
    ]);
    expect(calledUrls[0].signal).toBeInstanceOf(AbortSignal);
    expect(calledUrls[0].signal?.aborted).toBe(true);
    expect(calledUrls[1].signal).toBeInstanceOf(AbortSignal);
    expect(calledUrls[1].abortedAtCall).toBe(false);
    expect(timeoutCalls).toEqual([4_000, 4_000]);
  });

  it('6. VAULT_BLIND_FILL (grants/redeem) passes AbortSignal.timeout and falls back from stalled :8765 to :8741', async () => {
    const { env } = await setupBackgroundEnv({ vaultExtensionToken: 'vext_tok_1' });
    env.tabsGet.mockResolvedValue({
      id: 9,
      url: 'https://checkout.example/pay',
      active: true,
      incognito: false,
    });

    const origTimeout = AbortSignal.timeout.bind(AbortSignal);
    const timeoutCalls: number[] = [];
    vi.spyOn(AbortSignal, 'timeout').mockImplementation((ms: number) => {
      timeoutCalls.push(ms);
      return origTimeout(20);
    });

    const calledUrls: Array<{ url: string; signal?: AbortSignal | null; abortedAtCall: boolean }> = [];
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string, init?: RequestInit) => {
        calledUrls.push({ url, signal: init?.signal, abortedAtCall: Boolean(init?.signal?.aborted) });
        if (url === 'http://127.0.0.1:8765/api/vault/grants/redeem') {
          return stalledFetchPromise(init?.signal);
        }
        return Promise.resolve(
          new Response(
            JSON.stringify({
              ok: true,
              bound_origin: 'https://checkout.example',
              fields: { card_number: '4242424242424242' },
            }),
            { status: 200 },
          ),
        );
      }),
    );

    const res = await env.dispatchMessage({
      type: 'VAULT_BLIND_FILL',
      grantToken: 'grant_tok_1',
      tabId: 9,
      pageUrl: 'https://checkout.example/pay',
    });
    expect(res).toMatchObject({
      ok: true,
      boundOrigin: 'https://checkout.example',
      filledFields: ['password'],
    });
    expect(calledUrls.map((c) => c.url)).toEqual([
      'http://127.0.0.1:8765/api/vault/grants/redeem',
      'http://127.0.0.1:8741/api/vault/grants/redeem',
    ]);
    expect(calledUrls[0].signal).toBeInstanceOf(AbortSignal);
    expect(calledUrls[0].signal?.aborted).toBe(true);
    expect(calledUrls[1].signal).toBeInstanceOf(AbortSignal);
    expect(calledUrls[1].abortedAtCall).toBe(false);
    expect(timeoutCalls).toEqual([5_000, 5_000]);
  });

  it('7. VaultPairingStore.claim (pair/claim) passes AbortSignal.timeout and resolves offline promptly on stall', async () => {
    const store = new VaultPairingStore(memoryStorage());
    await store.save({
      pairId: 'vp_stall',
      baseUrl: 'http://127.0.0.1:8765',
      approveUrl: 'http://127.0.0.1:8765/#/vault?pair=vp_stall',
      expiresAt: 5_000_000,
    });

    const origTimeout = AbortSignal.timeout.bind(AbortSignal);
    const timeoutCalls: number[] = [];
    vi.spyOn(AbortSignal, 'timeout').mockImplementation((ms: number) => {
      timeoutCalls.push(ms);
      return origTimeout(20);
    });

    let seenSignal: AbortSignal | null | undefined;
    const res = await store.claim({
      now: 1_000_000,
      onPaired: async () => {},
      fetchFn: ((_url: string, init?: RequestInit) => {
        seenSignal = init?.signal;
        expect(init?.redirect).toBe('error');
        expect(init?.credentials).toBe('omit');
        expect(init?.signal).toBeInstanceOf(AbortSignal);
        expect(init?.signal?.aborted).toBe(false);
        return stalledFetchPromise(init?.signal);
      }) as unknown as typeof fetch,
    });

    expect(res.ok).toBe(false);
    expect(res.status).toBe('offline');
    expect(seenSignal?.aborted).toBe(true);
    expect(timeoutCalls).toEqual([VAULT_PAIR_CLAIM_TIMEOUT_MS]);
    // Pending pair state is preserved so the next alarm/poll can retry cleanly
    expect((await store.load(1_000_100))?.pairId).toBe('vp_stall');
  });

  it('gracefully omits signal if AbortSignal.timeout is unavailable in a mocked runtime', async () => {
    const origTimeoutDesc = Object.getOwnPropertyDescriptor(AbortSignal, 'timeout');
    Object.defineProperty(AbortSignal, 'timeout', { configurable: true, value: undefined });
    try {
      const store = new VaultPairingStore(memoryStorage());
      await store.save({
        pairId: 'vp_nosig',
        baseUrl: 'http://127.0.0.1:8765',
        approveUrl: 'http://127.0.0.1:8765/#/vault?pair=vp_nosig',
        expiresAt: 5_000_000,
      });
      let receivedInit: RequestInit | undefined;
      const claimRes = await store.claim({
        now: 1_000_000,
        onPaired: async () => {},
        fetchFn: (async (_url: string, init?: RequestInit) => {
          receivedInit = init;
          return new Response(JSON.stringify({ ok: true, status: 'pending' }), { status: 200 });
        }) as unknown as typeof fetch,
      });
      expect(claimRes).toEqual({ ok: true, status: 'pending' });
      expect(receivedInit).toBeDefined();
      expect('signal' in (receivedInit || {})).toBe(false);
    } finally {
      if (origTimeoutDesc) {
        Object.defineProperty(AbortSignal, 'timeout', origTimeoutDesc);
      }
    }
  });
});

describe('Wave 3O-3: pollAndApplyPendingBlindFill offline cooldown & per-(tabId, origin) in-flight dedup', () => {
  it('coalesces concurrent same-(tabId, origin) polls & chrome.tabs.onUpdated bursts while isolating distinct tabs/origins', async () => {
    const { bg, env } = await setupBackgroundEnv({ vaultExtensionToken: 'vext_tok_1' });
    bg.resetVaultGrantPollStateForTest();

    const tabsById: Record<number, { id: number; url: string; active: boolean; incognito: boolean; windowId: number }> = {
      42: { id: 42, url: 'https://bank.example/login', active: true, incognito: false, windowId: 1 },
      43: { id: 43, url: 'https://bank.example/login', active: true, incognito: false, windowId: 2 },
    };
    env.tabsGet.mockImplementation(async (id: number) => tabsById[id] ?? null);

    let releaseFirstPull!: () => void;
    let pullCalls = 0;
    const pulledOrigins: string[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string, init?: RequestInit) => {
        if (!url.endsWith('/api/vault/grants/pull')) {
          return Promise.resolve(new Response(JSON.stringify({ ok: true }), { status: 200 }));
        }
        pullCalls += 1;
        const body = JSON.parse(String(init?.body || '{}')) as { current_origin?: string };
        pulledOrigins.push(body.current_origin || '');
        if (pullCalls === 1) {
          return new Promise<Response>((resolve) => {
            releaseFirstPull = () =>
              resolve(new Response(JSON.stringify({ ok: true, has_pending: false }), { status: 200 }));
          });
        }
        return Promise.resolve(new Response(JSON.stringify({ ok: true, has_pending: false }), { status: 200 }));
      }),
    );

    // Three rapid concurrent polls for the same (tabId=42, origin=https://bank.example) coalesce into ONE fetch
    const p1 = bg.pollAndApplyPendingBlindFill(42, 'https://bank.example/login');
    const p2 = bg.pollAndApplyPendingBlindFill(42, 'https://bank.example/login?redirect=1');
    const p3 = bg.pollAndApplyPendingBlindFill(42, 'https://bank.example/dashboard');

    await vi.waitFor(() => expect(pullCalls).toBe(1));

    // A different tab (43) on the same origin is NOT coalesced with tab 42
    const pOtherTab = bg.pollAndApplyPendingBlindFill(43, 'https://bank.example/login');
    await vi.waitFor(() => expect(pullCalls).toBe(2));
    expect(await pOtherTab).toEqual({ ok: true, hasPending: false, boundOrigin: 'https://bank.example' });

    // A different origin on tab 42 is NOT coalesced with https://bank.example
    tabsById[42] = { id: 42, url: 'https://other.example/pay', active: true, incognito: false, windowId: 1 };
    const pOtherOrigin = bg.pollAndApplyPendingBlindFill(42, 'https://other.example/pay');
    await vi.waitFor(() => expect(pullCalls).toBe(3));
    expect(await pOtherOrigin).toEqual({ ok: true, hasPending: false, boundOrigin: 'https://other.example' });

    // Release the coalesced first poll: all 3 callers receive the exact same resolved result
    releaseFirstPull();
    const [r1, r2, r3] = await Promise.all([p1, p2, p3]);
    expect(r1).toEqual({ ok: true, hasPending: false, boundOrigin: 'https://bank.example' });
    expect(r2).toEqual(r1);
    expect(r3).toEqual(r1);
    expect(pullCalls).toBe(3);

    // After in-flight completes on a live Hub, an immediate follow-up fires fresh and applies a newly arrived grant!
    tabsById[42] = { id: 42, url: 'https://bank.example/login', active: true, incognito: false, windowId: 1 };
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        if (url.endsWith('/api/vault/grants/pull')) {
          pullCalls += 1;
          return new Response(
            JSON.stringify({
              ok: true,
              has_pending: true,
              grant_id: 'g_live_2',
              bound_origin: 'https://bank.example',
              fields: { password: 'fresh-password' },
            }),
            { status: 200 },
          );
        }
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }),
    );
    const liveGrantRes = await bg.pollAndApplyPendingBlindFill(42, 'https://bank.example/login');
    expect(liveGrantRes).toMatchObject({
      ok: true,
      hasPending: true,
      boundOrigin: 'https://bank.example',
      filledFields: ['password'],
    });
    expect(pullCalls).toBe(4);
  });

  it('deduplicates rapid chrome.tabs.onUpdated completion bursts for the same (tabId, origin)', async () => {
    const { bg, env } = await setupBackgroundEnv({ vaultExtensionToken: 'vext_tok_1' });
    bg.resetVaultGrantPollStateForTest();
    env.tabsGet.mockResolvedValue({
      id: 77,
      url: 'https://app.example/checkout',
      active: true,
      incognito: false,
      windowId: 1,
    });

    let releasePull!: () => void;
    let pullCalls = 0;
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string) => {
        if (url.endsWith('/api/vault/grants/pull')) {
          pullCalls += 1;
          return new Promise<Response>((resolve) => {
            releasePull = () =>
              resolve(new Response(JSON.stringify({ ok: true, has_pending: false }), { status: 200 }));
          });
        }
        // Ignore active-tab telemetry calls
        return Promise.resolve(new Response(JSON.stringify({ ok: true }), { status: 200 }));
      }),
    );

    const tab = {
      id: 77,
      url: 'https://app.example/checkout',
      active: true,
      incognito: false,
      windowId: 1,
    } as chrome.tabs.Tab;

    // Fire 4 rapid onUpdated(status='complete') bursts in the same tick
    for (let i = 0; i < 4; i += 1) {
      for (const listener of env.onUpdatedListeners) {
        listener(77, { status: 'complete' }, tab);
      }
    }

    await vi.waitFor(() => expect(pullCalls).toBe(1));
    // Fire 2 more while the pull is still in flight
    for (const listener of env.onUpdatedListeners) {
      listener(77, { status: 'complete' }, tab);
      listener(77, { status: 'complete' }, { ...tab, url: 'https://app.example/checkout?step=2' } as chrome.tabs.Tab);
    }
    await new Promise((r) => setTimeout(r, 25));
    expect(pullCalls).toBe(1);

    releasePull();
    await new Promise((r) => setTimeout(r, 15));
  });

  it('enforces 12s offline cooldown (vaultGrantsOfflineUntil) on unreachable Hub and resets after expiry, popup actions, or pairing', async () => {
    const { bg, env } = await setupBackgroundEnv({ vaultExtensionToken: 'vext_tok_1' });
    bg.resetVaultGrantPollStateForTest();
    env.tabsGet.mockResolvedValue({
      id: 55,
      url: 'https://portal.example/signin',
      active: true,
      incognito: false,
      windowId: 1,
    });

    let pullCalls = 0;
    const offlineFetch = vi.fn(async (url: string) => {
      if (url.endsWith('/api/vault/grants/pull')) {
        pullCalls += 1;
      }
      throw new Error('ECONNREFUSED');
    });
    vi.stubGlobal('fetch', offlineFetch);

    // 1. Initial failure probes both :8765 and :8741, then engages 12s cooldown
    const fail1 = await bg.pollAndApplyPendingBlindFill(55, 'https://portal.example/signin', {}, { nowMs: 100_000 });
    expect(fail1.ok).toBe(false);
    expect(fail1.skipped).toBeUndefined();
    expect(pullCalls).toBe(2); // :8765 + :8741

    // 2. Calls within the 12s cooldown window skip immediately with zero fetches
    const cooled1 = await bg.pollAndApplyPendingBlindFill(55, 'https://portal.example/signin', {}, { nowMs: 105_000 });
    expect(cooled1).toMatchObject({ ok: false, skipped: true, reason: 'offline_cooldown' });
    const cooled2 = await bg.pollAndApplyPendingBlindFill(55, 'https://portal.example/signin', {}, { nowMs: 111_999 });
    expect(cooled2).toMatchObject({ ok: false, skipped: true, reason: 'offline_cooldown' });
    expect(pullCalls).toBe(2);

    // 3. Unprivileged content tab sending VAULT_PAIR_STATUS or VAULT_POLL_PENDING_FILL cannot reset cooldown
    const tabSender: chrome.runtime.MessageSender = {
      id: 'test-ext-id',
      frameId: 0,
      tab: { id: 55, windowId: 1, active: true, incognito: false, url: 'https://portal.example/signin' } as chrome.tabs.Tab,
    };
    expect(await env.dispatchMessage({ type: 'VAULT_PAIR_STATUS' }, tabSender)).toEqual({
      ok: false,
      error: 'forbidden',
    });
    expect(
      await bg.pollAndApplyPendingBlindFill(55, 'https://portal.example/signin', {}, { nowMs: 106_000 }),
    ).toMatchObject({ skipped: true, reason: 'offline_cooldown' });
    expect(pullCalls).toBe(2);

    // 4. After 12s cooldown expires (nowMs = 112_000), polling resumes automatically and clears cooldown on success
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        if (url.endsWith('/api/vault/grants/pull')) {
          pullCalls += 1;
          return new Response(JSON.stringify({ ok: true, has_pending: false }), { status: 200 });
        }
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }),
    );
    const resumed = await bg.pollAndApplyPendingBlindFill(55, 'https://portal.example/signin', {}, { nowMs: 112_000 });
    expect(resumed).toEqual({ ok: true, hasPending: false, boundOrigin: 'https://portal.example' });
    expect(pullCalls).toBe(3);

    // 5. Re-engage cooldown, then verify manual popup VAULT_POLL_PENDING_FILL immediately bypasses & resets it
    vi.stubGlobal('fetch', offlineFetch);
    const fail2 = await bg.pollAndApplyPendingBlindFill(55, 'https://portal.example/signin', {}, { nowMs: 200_000 });
    expect(fail2.ok).toBe(false);
    expect(pullCalls).toBe(5);
    expect(
      await bg.pollAndApplyPendingBlindFill(55, 'https://portal.example/signin', {}, { nowMs: 201_000 }),
    ).toMatchObject({ skipped: true, reason: 'offline_cooldown' });

    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        if (url.endsWith('/api/vault/grants/pull')) {
          pullCalls += 1;
          return new Response(
            JSON.stringify({
              ok: true,
              has_pending: true,
              grant_id: 'g_manual_reset',
              bound_origin: 'https://portal.example',
              fields: { password: 'manual-secret' },
            }),
            { status: 200 },
          );
        }
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }),
    );
    const manualRes = await env.dispatchMessage({
      type: 'VAULT_POLL_PENDING_FILL',
      tabId: 55,
      pageUrl: 'https://portal.example/signin',
    });
    expect(manualRes).toMatchObject({ ok: true, hasPending: true, filledFields: ['password'] });
    expect(pullCalls).toBe(6);

    // 6. Re-engage cooldown, then verify VAULT_PAIR_STATUS popup action resets cooldown immediately
    vi.stubGlobal('fetch', offlineFetch);
    await bg.pollAndApplyPendingBlindFill(55, 'https://portal.example/signin', {}, { nowMs: 300_000 });
    expect(
      await bg.pollAndApplyPendingBlindFill(55, 'https://portal.example/signin', {}, { nowMs: 301_000 }),
    ).toMatchObject({ skipped: true, reason: 'offline_cooldown' });

    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        if (url.endsWith('/api/vault/extension/pair/status')) {
          return new Response(JSON.stringify({ paired: true, matched_origin: true, token_valid: true }), { status: 200 });
        }
        if (url.endsWith('/api/vault/grants/pull')) {
          pullCalls += 1;
          return new Response(JSON.stringify({ ok: true, has_pending: false }), { status: 200 });
        }
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }),
    );
    const statusRes = await env.dispatchMessage({ type: 'VAULT_PAIR_STATUS' });
    expect(statusRes).toEqual({ online: true, paired: true, pending: false });
    const afterStatusPoll = await bg.pollAndApplyPendingBlindFill(
      55,
      'https://portal.example/signin',
      {},
      { nowMs: 302_000 },
    );
    expect(afterStatusPoll).toEqual({ ok: true, hasPending: false, boundOrigin: 'https://portal.example' });
  });

  it('blocks chrome.tabs.onUpdated blind-fill storm during offline cooldown and resets immediately when pairing completes', async () => {
    const { bg, env } = await setupBackgroundEnv({ vaultExtensionToken: 'vext_tok_stale' });
    bg.resetVaultGrantPollStateForTest();
    env.tabsGet.mockResolvedValue({
      id: 88,
      url: 'https://console.example/login',
      active: true,
      incognito: false,
      windowId: 1,
    });

    // Engage cooldown via 403 pairing rejected (e.g., stale token)
    let pullCalls = 0;
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        if (url.endsWith('/api/vault/grants/pull')) {
          pullCalls += 1;
          return new Response(JSON.stringify({ detail: 'unpaired' }), { status: 403 });
        }
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }),
    );

    const rejected = await bg.pollAndApplyPendingBlindFill(88, 'https://console.example/login');
    expect(rejected).toMatchObject({ ok: false, pairingRequired: true });
    expect(pullCalls).toBe(1);

    // Subsequent onUpdated navigations during the 12s cooldown must NOT trigger /api/vault/grants/pull
    const tab = {
      id: 88,
      url: 'https://console.example/login',
      active: true,
      incognito: false,
      windowId: 1,
    } as chrome.tabs.Tab;
    for (const listener of env.onUpdatedListeners) {
      listener(88, { status: 'complete' }, tab);
    }
    await new Promise((r) => setTimeout(r, 25));
    expect(pullCalls).toBe(1);

    // Simulate pairing succeeding via PAIR_CLAIM_ALARM -> tryClaimPendingPair -> onPaired resets vaultGrantsOfflineUntil
    env.localStore.context_hub_vault_pending_pair_v1 = {
      pairId: 'vp_fresh',
      baseUrl: 'http://127.0.0.1:8765',
      approveUrl: 'http://127.0.0.1:8765/#/vault?pair=vp_fresh',
      expiresAt: Date.now() + 60_000,
    };
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        if (url.endsWith('/api/vault/extension/pair/claim')) {
          return new Response(
            JSON.stringify({ ok: true, status: 'paired', extension_token: 'vext_fresh_tok' }),
            { status: 200 },
          );
        }
        if (url.endsWith('/api/vault/grants/pull')) {
          pullCalls += 1;
          return new Response(JSON.stringify({ ok: true, has_pending: false }), { status: 200 });
        }
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }),
    );

    expect(env.onAlarmListeners.length).toBeGreaterThan(0);
    env.onAlarmListeners[0]({ name: 'context_hub_vault_pair_claim', scheduledTime: Date.now() });
    await vi.waitFor(() => {
      const cfg = env.localStore.context_hub_settings_v1 as Record<string, unknown>;
      expect(cfg.vaultExtensionToken).toBe('vext_fresh_tok');
    });

    // Immediately after pairing succeeds (still well within original 12s window), poll resumes with ZERO wait
    const afterPair = await bg.pollAndApplyPendingBlindFill(88, 'https://console.example/login');
    expect(afterPair).toEqual({ ok: true, hasPending: false, boundOrigin: 'https://console.example' });
    expect(pullCalls).toBe(2);
  });

  it('clears in-flight dedup map on rejection and resets cooldown on VAULT_PAIR_START and VAULT_BLIND_FILL', async () => {
    const { bg, env } = await setupBackgroundEnv({ vaultExtensionToken: 'vext_tok_1' });
    bg.resetVaultGrantPollStateForTest();
    env.tabsGet.mockResolvedValue({
      id: 91,
      url: 'https://vault-check.example/form',
      active: true,
      incognito: false,
      windowId: 1,
    });

    // 1. Mid-flight storage rejection must still clear pendingBlindFillInFlight via finally
    const origGet = chrome.storage.local.get;
    chrome.storage.local.get = (async () => {
      throw new Error('transient storage failure');
    }) as typeof chrome.storage.local.get;
    await expect(bg.pollAndApplyPendingBlindFill(91, 'https://vault-check.example/form')).rejects.toThrow(
      'transient storage failure',
    );
    chrome.storage.local.get = origGet;

    // Next call after rejection is NOT stuck on the failed promise
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response(JSON.stringify({ ok: true, has_pending: false }), { status: 200 })),
    );
    expect(await bg.pollAndApplyPendingBlindFill(91, 'https://vault-check.example/form')).toEqual({
      ok: true,
      hasPending: false,
      boundOrigin: 'https://vault-check.example',
    });

    // 2. Engage cooldown, then verify VAULT_PAIR_START and VAULT_BLIND_FILL each reset cooldown immediately
    vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('offline'); }));
    await bg.pollAndApplyPendingBlindFill(91, 'https://vault-check.example/form', {}, { nowMs: 400_000 });
    expect(
      await bg.pollAndApplyPendingBlindFill(91, 'https://vault-check.example/form', {}, { nowMs: 401_000 }),
    ).toMatchObject({ skipped: true, reason: 'offline_cooldown' });

    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        if (url.endsWith('/api/vault/extension/pair/start')) {
          return new Response(JSON.stringify({ pair_id: 'vp_reset' }), { status: 200 });
        }
        return new Response(JSON.stringify({ ok: true, has_pending: false }), { status: 200 });
      }),
    );
    expect(await env.dispatchMessage({ type: 'VAULT_PAIR_START' })).toMatchObject({ ok: true, pairId: 'vp_reset' });
    expect(
      await bg.pollAndApplyPendingBlindFill(91, 'https://vault-check.example/form', {}, { nowMs: 402_000 }),
    ).toEqual({ ok: true, hasPending: false, boundOrigin: 'https://vault-check.example' });

    // Re-engage cooldown, then verify VAULT_BLIND_FILL resets it immediately
    vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('offline'); }));
    await bg.pollAndApplyPendingBlindFill(91, 'https://vault-check.example/form', {}, { nowMs: 500_000 });
    expect(
      await bg.pollAndApplyPendingBlindFill(91, 'https://vault-check.example/form', {}, { nowMs: 501_000 }),
    ).toMatchObject({ skipped: true, reason: 'offline_cooldown' });

    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        if (url.endsWith('/api/vault/grants/redeem')) {
          return new Response(
            JSON.stringify({ ok: true, bound_origin: 'https://vault-check.example', fields: { password: 'x' } }),
            { status: 200 },
          );
        }
        return new Response(JSON.stringify({ ok: true, has_pending: false }), { status: 200 });
      }),
    );
    expect(
      await env.dispatchMessage({
        type: 'VAULT_BLIND_FILL',
        grantToken: 'gt_1',
        tabId: 91,
        pageUrl: 'https://vault-check.example/form',
      }),
    ).toMatchObject({ ok: true });
    expect(
      await bg.pollAndApplyPendingBlindFill(91, 'https://vault-check.example/form', {}, { nowMs: 502_000 }),
    ).toEqual({ ok: true, hasPending: false, boundOrigin: 'https://vault-check.example' });
  });
});
