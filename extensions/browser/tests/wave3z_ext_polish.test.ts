// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { fillFieldsInDocument } from '../src/blind_fill';
import { DEFAULT_SETTINGS } from '../src/types';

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

type OnActivatedListener = (activeInfo: chrome.tabs.TabActiveInfo) => void;

async function setupBackgroundEnv(initialSettings: Record<string, unknown> = {}) {
  vi.resetModules();
  const localStore: Record<string, unknown> = {
    context_hub_settings_v1: { ...DEFAULT_SETTINGS, ...initialSettings },
  };
  const sessionStore: Record<string, unknown> = {};
  const alarmsMap = new Map<string, chrome.alarms.AlarmCreateInfo>();
  const onMessageListeners: OnMessageListener[] = [];
  const onUpdatedListeners: OnUpdatedListener[] = [];
  const onActivatedListeners: OnActivatedListener[] = [];
  const onAlarmListeners: Array<(alarm: chrome.alarms.Alarm) => void> = [];
  const tabsGet = vi.fn();
  const tabsSendMessage = vi.fn(async () => ({ filledFields: ['password'], skippedFields: [] }));
  const tabsCreate = vi.fn(async () => ({}));
  const tabsQuery = vi.fn(async () => [] as Array<Partial<chrome.tabs.Tab>>);
  const windowsGet = vi.fn(async (id: number) => ({ id, focused: true, incognito: false }));
  const windowsGetLastFocused = vi.fn(async () => ({ id: 1, focused: true, incognito: false }));
  const idleQueryState = vi.fn(async () => 'active' as chrome.idle.IdleState);
  const alarmsCreate = vi.fn((name: string, info: chrome.alarms.AlarmCreateInfo) => {
    alarmsMap.set(name, info);
  });
  const alarmsClear = vi.fn(async (name: string) => alarmsMap.delete(name));
  const alarmsGet = vi.fn(async (name: string) =>
    alarmsMap.has(name) ? ({ name, scheduledTime: Date.now() } as chrome.alarms.Alarm) : null,
  );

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
      get: alarmsGet,
      create: alarmsCreate,
      clear: alarmsClear,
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
      onActivated: { addListener: (fn: OnActivatedListener) => onActivatedListeners.push(fn) },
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
      setBadgeText: vi.fn(async () => {}),
      setBadgeBackgroundColor: vi.fn(async () => {}),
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
      alarmsMap,
      alarmsCreate,
      alarmsClear,
      onUpdatedListeners,
      onActivatedListeners,
      onAlarmListeners,
      tabsGet,
      tabsSendMessage,
      tabsCreate,
      windowsGet,
      dispatchMessage,
    },
  };
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.useRealTimers();
  document.body.innerHTML = '';
});

describe('P1-B1: schedulePairClaimPoll exponential backoff & hard retry/duration cap', () => {
  it('applies deterministic backoff (2s -> 4s -> 8s -> 15s -> 30s) and stops at ~3min cap while keeping PAIR_CLAIM_ALARM', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-12-27T00:00:00Z'));

    const { bg, env } = await setupBackgroundEnv({ vaultExtensionToken: '' });
    bg.resetVaultGrantPollStateForTest();

    const claimTimestamps: number[] = [];
    const startTime = Date.now();
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        if (url.endsWith('/api/vault/extension/pair/start')) {
          return new Response(JSON.stringify({ pair_id: 'vp_backoff_1' }), { status: 200 });
        }
        if (url.endsWith('/api/vault/extension/pair/claim')) {
          claimTimestamps.push(Date.now() - startTime);
          return new Response(JSON.stringify({ ok: true, status: 'pending' }), { status: 200 });
        }
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }),
    );

    const startRes = await env.dispatchMessage({ type: 'VAULT_PAIR_START' });
    expect(startRes).toMatchObject({ ok: true, pairId: 'vp_backoff_1' });
    expect(env.alarmsMap.has('context_hub_vault_pair_claim')).toBe(true);
    expect(bg.getPairClaimPollStateForTest()).toMatchObject({ active: true, attempts: 1 });

    // Advance 10 full minutes — short-interval timer MUST stop at <= 180s (9 attempts: 2,6,14,29,59,89,119,149,179s)
    await vi.advanceTimersByTimeAsync(600_000);

    expect(claimTimestamps).toEqual([
      2_000,
      6_000,
      14_000,
      29_000,
      59_000,
      89_000,
      119_000,
      149_000,
      179_000,
    ]);
    expect(claimTimestamps.length).toBeLessThanOrEqual(bg.PAIR_CLAIM_POLL_MAX_ATTEMPTS);
    expect(claimTimestamps[claimTimestamps.length - 1]).toBeLessThanOrEqual(bg.PAIR_CLAIM_POLL_MAX_DURATION_MS);
    expect(bg.getPairClaimPollStateForTest().active).toBe(false);
    // PAIR_CLAIM_ALARM remains registered as the MV3 wakeup fallback
    expect(env.alarmsMap.has('context_hub_vault_pair_claim')).toBe(true);

    // No further setTimeout polling happens even after another 5 minutes
    await vi.advanceTimersByTimeAsync(300_000);
    expect(claimTimestamps).toHaveLength(9);

    bg.resetVaultGrantPollStateForTest();
  });

  it('caps polling when Workbench is offline and recovers cleanly via PAIR_CLAIM_ALARM once Workbench returns', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-12-27T01:00:00Z'));

    const { bg, env } = await setupBackgroundEnv({ vaultExtensionToken: '' });
    bg.resetVaultGrantPollStateForTest();

    let claimMode: 'offline' | 'paired' = 'offline';
    const claimOffsets: number[] = [];
    const t0 = Date.now();
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        if (url.endsWith('/api/vault/extension/pair/start')) {
          return new Response(JSON.stringify({ pair_id: 'vp_offline_1' }), { status: 200 });
        }
        if (url.endsWith('/api/vault/extension/pair/claim')) {
          claimOffsets.push(Date.now() - t0);
          if (claimMode === 'offline') {
            throw new Error('ECONNREFUSED');
          }
          return new Response(
            JSON.stringify({ ok: true, status: 'paired', extension_token: 'vext_recovered_tok' }),
            { status: 200 },
          );
        }
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }),
    );

    const startRes = await env.dispatchMessage({ type: 'VAULT_PAIR_START' });
    expect(startRes).toMatchObject({ ok: true, pairId: 'vp_offline_1' });

    // Exhaust the 3-minute timer cap while Workbench is offline (expiresAt is 5 min)
    await vi.advanceTimersByTimeAsync(200_000);
    expect(claimOffsets).toEqual([2_000, 6_000, 14_000, 29_000, 59_000, 89_000, 119_000, 149_000, 179_000]);
    expect(bg.getPairClaimPollStateForTest().active).toBe(false);
    expect(env.alarmsMap.has('context_hub_vault_pair_claim')).toBe(true);

    // Workbench comes back online at T+210s and PAIR_CLAIM_ALARM fires -> claims token & clears alarm
    claimMode = 'paired';
    await vi.advanceTimersByTimeAsync(10_000);
    env.onAlarmListeners[0]({ name: 'context_hub_vault_pair_claim', scheduledTime: Date.now() });
    await vi.waitFor(() => {
      const cfg = env.localStore.context_hub_settings_v1 as Record<string, unknown>;
      expect(cfg.vaultExtensionToken).toBe('vext_recovered_tok');
    });
    expect(env.alarmsMap.has('context_hub_vault_pair_claim')).toBe(false);
    expect(claimOffsets).toHaveLength(10);

    bg.resetVaultGrantPollStateForTest();
  });

  it('restarts bounded backoff on user VAULT_PAIR_START re-click without spawning duplicate timer loops and stops immediately on paired/rejected', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-12-27T02:00:00Z'));

    const { bg, env } = await setupBackgroundEnv({ vaultExtensionToken: '' });
    bg.resetVaultGrantPollStateForTest();

    let claimCount = 0;
    let mode: 'pending' | 'rejected' = 'pending';
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        if (url.endsWith('/api/vault/extension/pair/start')) {
          return new Response(JSON.stringify({ pair_id: 'vp_reclick_1' }), { status: 200 });
        }
        if (url.endsWith('/api/vault/extension/pair/claim')) {
          claimCount += 1;
          if (mode === 'rejected') {
            return new Response(JSON.stringify({ ok: false, detail: 'denied' }), { status: 403 });
          }
          return new Response(JSON.stringify({ ok: true, status: 'pending' }), { status: 200 });
        }
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }),
    );

    await env.dispatchMessage({ type: 'VAULT_PAIR_START' });
    // Let first 2 attempts fire (2s, 4s -> t=6s)
    await vi.advanceTimersByTimeAsync(6_000);
    expect(claimCount).toBe(2);

    // User clicks pair button again while pending: immediate claim (#3) + resets backoff to 2s (single timer chain)
    const reclick = await env.dispatchMessage({ type: 'VAULT_PAIR_START' });
    expect(reclick).toMatchObject({ ok: true, pairId: 'vp_reclick_1' });
    expect(claimCount).toBe(3);
    expect(bg.getPairClaimPollStateForTest()).toMatchObject({ active: true, attempts: 1 });

    // Next attempt fires at +2s (not +8s from stale timer!)
    await vi.advanceTimersByTimeAsync(2_000);
    expect(claimCount).toBe(4);

    // Now Workbench rejects on the next (+4s) claim -> cancels timer & clears alarm immediately
    mode = 'rejected';
    await vi.advanceTimersByTimeAsync(4_000);
    expect(claimCount).toBe(5);
    expect(bg.getPairClaimPollStateForTest().active).toBe(false);
    expect(env.alarmsMap.has('context_hub_vault_pair_claim')).toBe(false);

    // Advancing further causes zero additional claims
    await vi.advanceTimersByTimeAsync(120_000);
    expect(claimCount).toBe(5);
  });

  it('enforces PAIR_CLAIM_POLL_MAX_ATTEMPTS (12) even if system clock does not advance', async () => {
    vi.useFakeTimers();
    const frozenNow = new Date('2026-12-27T03:00:00Z').getTime();
    vi.setSystemTime(frozenNow);

    const { bg, env } = await setupBackgroundEnv({ vaultExtensionToken: '' });
    bg.resetVaultGrantPollStateForTest();

    // Freeze Date.now() so elapsedMs stays 0 while fake timers still fire timeouts
    const nowSpy = vi.spyOn(Date, 'now').mockReturnValue(frozenNow);

    let claimCalls = 0;
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        if (url.endsWith('/api/vault/extension/pair/start')) {
          return new Response(JSON.stringify({ pair_id: 'vp_cap12' }), { status: 200 });
        }
        if (url.endsWith('/api/vault/extension/pair/claim')) {
          claimCalls += 1;
          return new Response(JSON.stringify({ ok: true, status: 'pending' }), { status: 200 });
        }
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }),
    );

    await env.dispatchMessage({ type: 'VAULT_PAIR_START' });
    await vi.advanceTimersByTimeAsync(1_000_000);

    expect(claimCalls).toBe(bg.PAIR_CLAIM_POLL_MAX_ATTEMPTS);
    expect(bg.getPairClaimPollStateForTest().active).toBe(false);

    nowSpy.mockRestore();
    bg.resetVaultGrantPollStateForTest();
  });
});

describe('P2-B2: GET_STATUS desktop privilege gate blocks unprivileged senders & hub probes', () => {
  it('blocks tab/subframe/foreign/non-popup senders from GET_STATUS with zero loopback probes while preserving popup', async () => {
    const { env } = await setupBackgroundEnv({
      ownerToken: 'owner_tok_secret',
      vaultExtensionToken: 'vault_tok_secret',
      blockedDomains: ['private.internal.example'],
    });
    const fetchSpy = vi.fn(async () => new Response(JSON.stringify({ ok: true }), { status: 200 }));
    vi.stubGlobal('fetch', fetchSpy);

    const blockedSenders: chrome.runtime.MessageSender[] = [
      {
        id: 'test-ext-id',
        frameId: 0,
        url: 'https://untrusted.example/page',
        tab: { id: 10, windowId: 1, active: true, incognito: false, url: 'https://untrusted.example/page' } as chrome.tabs.Tab,
      },
      {
        id: 'test-ext-id',
        frameId: 2,
        url: 'chrome-extension://test-ext-id/popup.html',
      },
      {
        id: 'other-extension-id',
        url: 'chrome-extension://test-ext-id/popup.html',
      },
      {
        id: 'test-ext-id',
        url: 'chrome-extension://test-ext-id/options.html',
      },
      {
        id: 'test-ext-id',
        url: 'https://evil.example/popup.html',
      },
      {},
    ];

    for (const sender of blockedSenders) {
      const res = await env.dispatchMessage({ type: 'GET_STATUS' }, sender);
      expect(res).toEqual({ ok: false, error: 'forbidden' });
      expect(res).not.toHaveProperty('online');
      expect(res).not.toHaveProperty('activeHubUrl');
      expect(res).not.toHaveProperty('queuedCount');
      expect(res).not.toHaveProperty('heldCount');
      expect(res).not.toHaveProperty('aiQueue');
      expect(res).not.toHaveProperty('lostCount');
      expect(res).not.toHaveProperty('settings');
    }
    expect(fetchSpy).not.toHaveBeenCalled();

    // Genuine popup sender receives complete desktop status
    const popupRes = await env.dispatchMessage(
      { type: 'GET_STATUS' },
      { id: 'test-ext-id', url: 'chrome-extension://test-ext-id/popup.html' },
    );
    expect(popupRes).toMatchObject({
      online: true,
      activeHubUrl: 'http://127.0.0.1:8765',
      queuedCount: 0,
      heldCount: 0,
      lostCount: 0,
    });
    expect((popupRes.settings as Record<string, unknown>).blockedDomains).toContain('private.internal.example');
    expect((popupRes.settings as Record<string, unknown>).ownerToken).toBe('owner_tok_secret');
    expect(fetchSpy).toHaveBeenCalled();
  });
});

describe('P2-B3: Per-navigation blind-fill pull cooldown & immediate grant/approval bypass', () => {
  it('throttles rapid same-origin and cross-origin tabs.onUpdated navigations when no grant is pending, then resumes after TTL', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-12-27T04:00:00Z'));

    const { bg, env } = await setupBackgroundEnv({ vaultExtensionToken: 'vext_nav_1' });
    bg.resetVaultGrantPollStateForTest();

    let currentTab = {
      id: 42,
      url: 'https://shop.example/page-1',
      active: true,
      incognito: false,
      windowId: 1,
    };
    env.tabsGet.mockImplementation(async () => currentTab);

    const pulledOrigins: string[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string, init?: RequestInit) => {
        if (url.endsWith('/api/vault/grants/pull')) {
          const body = JSON.parse(String(init?.body || '{}')) as { current_origin?: string };
          pulledOrigins.push(body.current_origin || '');
          return new Response(JSON.stringify({ ok: true, has_pending: false }), { status: 200 });
        }
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }),
    );

    const fireComplete = (url: string) => {
      currentTab = { ...currentTab, url };
      for (const listener of env.onUpdatedListeners) {
        listener(42, { status: 'complete' }, currentTab as chrome.tabs.Tab);
      }
    };

    // 1. Initial navigation to shop.example fires 1 pull
    fireComplete('https://shop.example/page-1');
    await vi.waitFor(() => expect(pulledOrigins).toEqual(['https://shop.example']));

    // 2. Rapid SPA / multi-page navigations on shop.example within 8s are suppressed
    await vi.advanceTimersByTimeAsync(1_000);
    fireComplete('https://shop.example/page-2');
    await vi.advanceTimersByTimeAsync(500);
    fireComplete('https://shop.example/page-3');
    await Promise.resolve();
    expect(pulledOrigins).toEqual(['https://shop.example']);

    // 3. Cross-origin navigation within global burst window (t = 1.5s < 2s) is also suppressed
    fireComplete('https://news.example/article-1');
    await Promise.resolve();
    expect(pulledOrigins).toEqual(['https://shop.example']);

    // 4. After global burst window expires (t = 2.5s >= 2s), a distinct origin pulls cleanly
    await vi.advanceTimersByTimeAsync(1_000); // total 2.5s
    fireComplete('https://bank.example/login');
    await vi.waitFor(() => expect(pulledOrigins).toEqual(['https://shop.example', 'https://bank.example']));

    // 5. At t = 5s (global expired, but shop.example still within 8s origin TTL), shop.example is STILL throttled
    await vi.advanceTimersByTimeAsync(2_500); // total 5s
    fireComplete('https://shop.example/page-4');
    await Promise.resolve();
    expect(pulledOrigins).toEqual(['https://shop.example', 'https://bank.example']);

    // 6. After shop.example's 8s per-origin TTL expires (t = 8.5s), shop.example pulls fresh again
    await vi.advanceTimersByTimeAsync(3_500); // total 8.5s
    fireComplete('https://shop.example/page-5');
    await vi.waitFor(() =>
      expect(pulledOrigins).toEqual(['https://shop.example', 'https://bank.example', 'https://shop.example']),
    );
  });

  it('bypasses navigation cooldown immediately when hub signals pending grants, a grant is applied, user approves in Workbench/app, or popup acts', async () => {
    const { bg, env } = await setupBackgroundEnv({ vaultExtensionToken: 'vext_nav_2' });
    bg.resetVaultGrantPollStateForTest();

    const activeTab = {
      id: 60,
      url: 'https://checkout.example/pay',
      active: true,
      incognito: false,
      windowId: 1,
    };
    env.tabsGet.mockResolvedValue(activeTab);

    let pullCalls = 0;
    let nextPullBody: Record<string, unknown> = { ok: true, has_pending: false, has_pending_grants: true };
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        if (url.endsWith('/api/vault/grants/pull')) {
          pullCalls += 1;
          return new Response(JSON.stringify(nextPullBody), { status: 200 });
        }
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }),
    );

    // 1. Hub signals `has_pending_grants: true` -> NO cooldown engaged, immediate next nav poll runs
    const r1 = await bg.pollAndApplyPendingBlindFill(60, activeTab.url, {}, { navigationTriggered: true, nowMs: 100_000 });
    expect(r1).toEqual({ ok: true, hasPending: false, boundOrigin: 'https://checkout.example' });
    const r2 = await bg.pollAndApplyPendingBlindFill(60, activeTab.url, {}, { navigationTriggered: true, nowMs: 100_500 });
    expect(r2).toEqual({ ok: true, hasPending: false, boundOrigin: 'https://checkout.example' });
    expect(pullCalls).toBe(2);

    // 2. Hub returns plain `{ has_pending: false }` -> engages 8s origin cooldown
    nextPullBody = { ok: true, has_pending: false };
    await bg.pollAndApplyPendingBlindFill(60, activeTab.url, {}, { navigationTriggered: true, nowMs: 101_000 });
    expect(pullCalls).toBe(3);

    const skipped = await bg.pollAndApplyPendingBlindFill(60, activeTab.url, {}, { navigationTriggered: true, nowMs: 102_000 });
    expect(skipped).toMatchObject({ ok: true, skipped: true, reason: 'nav_origin_cooldown' });
    expect(pullCalls).toBe(3);

    // 3. Browser loses focus (user approves in Raw Memory.app Touch ID sheet) and regains focus -> clears cooldown immediately!
    env.windowsGet.mockResolvedValueOnce({ id: 1, focused: true, incognito: false });
    await bg.handleWindowFocusChanged(-1); // WINDOW_ID_NONE
    await bg.handleWindowFocusChanged(1);

    nextPullBody = {
      ok: true,
      has_pending: true,
      grant_id: 'g_touchid_1',
      bound_origin: 'https://checkout.example',
      fields: { password: 'approved-secret' },
    };
    const afterApproval = await bg.pollAndApplyPendingBlindFill(
      60,
      activeTab.url,
      {},
      { navigationTriggered: true, nowMs: 102_500 },
    );
    expect(afterApproval).toMatchObject({ ok: true, hasPending: true, filledFields: ['password'] });
    expect(pullCalls).toBe(4);

    // 4. Re-engage cooldown, then verify visiting local Workbench tab clears cooldown AND does not pull for Workbench itself
    nextPullBody = { ok: true, has_pending: false };
    await bg.pollAndApplyPendingBlindFill(60, activeTab.url, {}, { navigationTriggered: true, nowMs: 200_000 });
    expect(pullCalls).toBe(5);
    expect(
      await bg.pollAndApplyPendingBlindFill(60, activeTab.url, {}, { navigationTriggered: true, nowMs: 201_000 }),
    ).toMatchObject({ skipped: true, reason: 'nav_origin_cooldown' });

    const wbTab = {
      id: 61,
      url: 'http://127.0.0.1:8765/#/vault',
      active: true,
      incognito: false,
      windowId: 1,
    } as chrome.tabs.Tab;
    for (const listener of env.onUpdatedListeners) {
      listener(61, { status: 'complete' }, wbTab);
    }
    await new Promise((r) => setTimeout(r, 15));
    // Visiting Workbench itself must NOT trigger a /api/vault/grants/pull call
    expect(pullCalls).toBe(5);
    // Yet returning to checkout.example immediately bypasses the prior cooldown
    const afterWorkbench = await bg.pollAndApplyPendingBlindFill(
      60,
      activeTab.url,
      {},
      { navigationTriggered: true, nowMs: 201_500 },
    );
    expect(afterWorkbench).toEqual({ ok: true, hasPending: false, boundOrigin: 'https://checkout.example' });
    expect(pullCalls).toBe(6);

    // 5. Manual popup VAULT_POLL_PENDING_FILL always bypasses nav cooldown immediately
    expect(
      await bg.pollAndApplyPendingBlindFill(60, activeTab.url, {}, { navigationTriggered: true, nowMs: 202_000 }),
    ).toMatchObject({ skipped: true, reason: 'nav_origin_cooldown' });
    const manualRes = await env.dispatchMessage({
      type: 'VAULT_POLL_PENDING_FILL',
      tabId: 60,
      pageUrl: activeTab.url,
    });
    expect(manualRes).toEqual({ ok: true, hasPending: false, boundOrigin: 'https://checkout.example' });
    expect(pullCalls).toBe(7);
  });

  it('bounds the per-origin cooldown map across >128 distinct origins without unbounded growth', async () => {
    const { bg, env } = await setupBackgroundEnv({ vaultExtensionToken: 'vext_nav_cap' });
    bg.resetVaultGrantPollStateForTest();

    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response(JSON.stringify({ ok: true, has_pending: false }), { status: 200 })),
    );

    let now = 500_000;
    for (let i = 0; i < 140; i += 1) {
      const url = `https://site-${i}.example/page`;
      env.tabsGet.mockResolvedValueOnce({ id: 70, url, active: true, incognito: false, windowId: 1 });
      const res = await bg.pollAndApplyPendingBlindFill(70, url, {}, { navigationTriggered: true, nowMs: now });
      expect(res.skipped).toBeUndefined();
      // Step by 2.5s so global burst cooldown expires between distinct origins while newest origins remain tracked
      now += 2_500;
    }

    // Most recent origin (site-139) is still cooled down within its 8s window
    const recentSkip = await bg.pollAndApplyPendingBlindFill(
      70,
      'https://site-139.example/page',
      {},
      { navigationTriggered: true, nowMs: now - 1_000 },
    );
    expect(recentSkip).toMatchObject({ ok: true, skipped: true, reason: 'nav_origin_cooldown' });
  });
});

describe('P2-B4: blind_fill.ts explicitSel multi-match & ShadowRoot traversal', () => {
  it('skips non-fillable, hidden, and incompatible explicitSel matches in the same root until a valid control is found', () => {
    document.body.innerHTML = `
      <form>
        <div class="secret-field">Wrapper div</div>
        <input class="secret-field" type="hidden" id="hidden_pw" />
        <input class="secret-field" type="text" id="text_decoy" />
        <input class="secret-field" type="password" id="invisible_pw" style="display:none" />
        <input class="secret-field" type="password" id="disabled_pw" disabled />
        <input class="secret-field" type="password" id="real_pw" />
      </form>
    `;

    const res = fillFieldsInDocument(
      document,
      { password: 'MultiMatchSecret1!' },
      { password: '.secret-field' },
    );

    expect(res).toEqual({ filledFields: ['password'], skippedFields: [] });
    expect((document.getElementById('hidden_pw') as HTMLInputElement).value).toBe('');
    expect((document.getElementById('text_decoy') as HTMLInputElement).value).toBe('');
    expect((document.getElementById('invisible_pw') as HTMLInputElement).value).toBe('');
    expect((document.getElementById('disabled_pw') as HTMLInputElement).value).toBe('');
    expect((document.getElementById('real_pw') as HTMLInputElement).value).toBe('MultiMatchSecret1!');
  });

  it('continues across open ShadowRoots when light DOM or earlier ShadowRoot has a hidden/incompatible explicitSel match', () => {
    document.body.innerHTML = `
      <div class="cvv-box">Light DOM non-control</div>
      <input name="cvv" class="cvv-box" type="hidden" id="light_hidden_cvv" />
      <input name="cvv" class="cvv-box" type="search" id="light_search_cvv" />
      <div id="hidden-host" style="display:none"></div>
      <div id="shadow-host-1"></div>
      <div id="shadow-host-2"></div>
    `;

    // ShadowRoot 0: inside hidden host (must be skipped!)
    const hiddenHost = document.getElementById('hidden-host')!;
    const srHidden = hiddenHost.attachShadow({ mode: 'open' });
    srHidden.innerHTML = `<input class="cvv-box" type="tel" id="sr_hidden_cvv" />`;

    // ShadowRoot 1: contains only an incompatible textarea + readonly input (must be skipped!)
    const host1 = document.getElementById('shadow-host-1')!;
    const sr1 = host1.attachShadow({ mode: 'open' });
    sr1.innerHTML = `
      <textarea class="cvv-box" id="sr1_ta"></textarea>
      <input class="cvv-box" type="tel" id="sr1_readonly" readonly />
    `;

    // ShadowRoot 2: nested ShadowRoot containing the real visible compatible CVV input
    const host2 = document.getElementById('shadow-host-2')!;
    const sr2 = host2.attachShadow({ mode: 'open' });
    const innerHost = document.createElement('div');
    sr2.appendChild(innerHost);
    const sr2Nested = innerHost.attachShadow({ mode: 'open' });
    sr2Nested.innerHTML = `
      <input class="cvv-box" type="text" id="sr2_opacity_trap" style="opacity:0.01" />
      <input class="cvv-box" type="tel" id="sr2_real_cvv" />
    `;

    const res = fillFieldsInDocument(
      document,
      { cvv: '739' },
      { cvv: '.cvv-box' },
    );

    expect(res).toEqual({ filledFields: ['cvv'], skippedFields: [] });
    expect((document.getElementById('light_hidden_cvv') as HTMLInputElement).value).toBe('');
    expect((document.getElementById('light_search_cvv') as HTMLInputElement).value).toBe('');
    expect((srHidden.getElementById('sr_hidden_cvv') as HTMLInputElement).value).toBe('');
    expect((sr1.getElementById('sr1_ta') as HTMLTextAreaElement).value).toBe('');
    expect((sr1.getElementById('sr1_readonly') as HTMLInputElement).value).toBe('');
    expect((sr2Nested.getElementById('sr2_opacity_trap') as HTMLInputElement).value).toBe('');
    expect((sr2Nested.getElementById('sr2_real_cvv') as HTMLInputElement).value).toBe('739');
  });

  it('skips already-used controls when multiple fields share an explicitSel and still blocks all hidden/incompatible traps', () => {
    document.body.innerHTML = `
      <form>
        <input class="cred" type="password" id="cred_pw" />
        <input class="cred" type="text" id="cred_user" />
      </form>
    `;

    const sharedRes = fillFieldsInDocument(
      document,
      { username: 'alice@example.org', password: 'SharedSelectorPass!' },
      { username: '.cred', password: '.cred' },
    );
    expect(sharedRes.filledFields).toEqual(expect.arrayContaining(['password', 'username']));
    expect((document.getElementById('cred_pw') as HTMLInputElement).value).toBe('SharedSelectorPass!');
    expect((document.getElementById('cred_user') as HTMLInputElement).value).toBe('alice@example.org');

    // Adversarial: every explicitSel match across light DOM + ShadowRoot is a hidden trap or incompatible type
    document.body.innerHTML = `
      <input class="trap" type="text" id="trap_text" />
      <input class="trap" type="password" id="trap_clip" style="clip-path:inset(100%)" />
      <div id="trap-host"></div>
    `;
    const trapShadow = document.getElementById('trap-host')!.attachShadow({ mode: 'open' });
    trapShadow.innerHTML = `
      <input class="trap" type="search" id="trap_sr_search" />
      <input class="trap" type="password" id="trap_sr_offscreen" style="position:fixed;left:-9999px" />
    `;

    const blockedRes = fillFieldsInDocument(
      document,
      { password: 'NeverLeakSecret!' },
      { password: '.trap' },
    );
    expect(blockedRes).toEqual({ filledFields: [], skippedFields: ['password'] });
    expect((document.getElementById('trap_text') as HTMLInputElement).value).toBe('');
    expect((document.getElementById('trap_clip') as HTMLInputElement).value).toBe('');
    expect((trapShadow.getElementById('trap_sr_search') as HTMLInputElement).value).toBe('');
    expect((trapShadow.getElementById('trap_sr_offscreen') as HTMLInputElement).value).toBe('');
  });
});
