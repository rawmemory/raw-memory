import { aiSite } from './ai_routes';
import { acceptAi, aiQueueStatus, flushAi, probeAiReceiver, pruneAi } from './ai_delivery';
import { ALL_SITES, siteHome } from './ai_backfill';
import { HistoryWorker } from './ai_history_worker';

/**
 * MV3 Service Worker:
 * - Coordinates window focus (`chrome.windows.onFocusChanged`) and user activity (`chrome.idle`)
 *   to power the 3-layer effective dwell gate in content scripts, recovering live state across SW restarts.
 * - Enforces an unconditional Incognito firewall (`sender.tab?.incognito === true` is always dropped).
 * - Accepts captured BrowserRawEvents, pushes to Raw Memory Hub (`:8741`) or Workbench (`:8765`)
 *   `/api/v2/events/batch`, and spools offline events reliably in `chrome.storage.local` with alarm retry.
 * - Proxies `/api/v2/related?url=...` queries for the Promnesia-style Contextual Sidebar and updates
 *   the toolbar badge with match counts.
 */

import {
  canonicalizeUrl,
  containsInlineSecret,
  extractDomain,
  isAiDomainBlocked,
  redactInlineSecrets,
  sanitizeActiveTabPayload,
  stableShortHash,
} from './sanitizer';
import { chromeLocalStorageAdapter, EventSpool } from './spool';
import {
  DEFAULT_SETTINGS,
  isLocalHubUrl,
  isSafeLocalHubPageUrl,
  parseSettings,
  type ActiveTabReport,
  type BatchPostResult,
  type BrowserRawEvent,
  type ClipPrivacySetting,
  type ExtensionSettings,
  type RelatedResponse,
} from './types';
import { attributeTab, captureContext, newVisitId, pageRef } from './page_evidence';
import { hubEndpoints, isLocalHub } from './local_hub';
import { VaultPairingStore } from './vault_pairing';
import { changeReader, hasReaderAccess, readerController } from './store/controller';
import { activeReader, damaged, readerPopup, readerSettings, readerVisibility, WEB_ORIGINS } from './store/policy';
import { feedSite } from './feed_recipe';
import { keepPriorRestriction } from './observation_privacy';
import {
  ownsTabSourceId, protectStorage, recordTabSourceId, releaseTabSourceId, reversible as canUndo, undoHeaders,
  rememberRetryDestination, retryDestination,
} from './revocation';
import { admissible, forgetTab, invalidateLeads, mayDeliver, noteLink, registerDocument, validateObservations } from './observations';

const SETTINGS_KEY = 'context_hub_settings_v1';
if (typeof globalThis.chrome?.storage?.local?.setAccessLevel === 'function') {
  void protectStorage().catch(() => {});
  // Content contexts no longer receive local storage events. Send just a
  // refresh hint and let each script request its own redacted configuration.
  chrome.storage.onChanged?.addListener((changes, area) => {
    if (area !== 'local' || !(SETTINGS_KEY in changes)) return;
    const notice = { type: 'BROWSER_SETTINGS_CHANGED' };
    void chrome.tabs.query({}).then(tabs => {
      for (const tab of tabs) {
        if (!tab.incognito && tab.id !== undefined && extractHttpOrigin(tab.url)) {
          void chrome.tabs.sendMessage(tab.id, notice, { frameId: 0 }).catch(() => {});
        }
      }
    }).catch(() => {});
    if (!__READER_STORE__) void chrome.runtime.sendMessage(notice).catch(() => {});
  });
}
const histories: HistoryWorker[] = __READER_STORE__ ? [] : ALL_SITES.map(site => new HistoryWorker(loadSettings, site));
async function historyManaged(id?: number) {
  return !__READER_STORE__ && HistoryWorker.managedBy(histories, id);
}
const FLUSH_ALARM = 'context_hub_spool_flush';
const PAIR_CLAIM_ALARM = 'context_hub_vault_pair_claim';
const CONTEXT_MENU_CLIP_ID = 'raw-memory-clip-selection';
const CONTEXT_MENU_NOTE_ID = 'raw-memory-note';
const storageAdapter = chromeLocalStorageAdapter();
const spool = new EventSpool(storageAdapter);
let pairingStore: VaultPairingStore;
if (!__READER_STORE__) pairingStore = new VaultPairingStore(storageAdapter);
let reader: ReturnType<typeof readerController>;
if (__READER_STORE__) {
  reader = readerController(SETTINGS_KEY, spool, registerContextMenus);
  chrome.permissions.onRemoved.addListener(change => {
    if (change.origins?.length) void reader.reconcileAccess().catch(() => {});
  });
}

const ACTIVE_TAB_OFFLINE_COOLDOWN_MS = 12_000;
const ACTIVE_TAB_FETCH_TIMEOUT_MS = 1_500;
const RELATED_FETCH_TIMEOUT_MS = 5_000;
const VAULT_GRANTS_OFFLINE_COOLDOWN_MS = 12_000;
const VAULT_GRANTS_FETCH_TIMEOUT_MS = 3_000;
const VAULT_PAIR_STATUS_TIMEOUT_MS = 3_000;
const VAULT_PAIR_START_TIMEOUT_MS = 4_000;
const VAULT_REDEEM_FETCH_TIMEOUT_MS = 5_000;
export const PAIR_CLAIM_POLL_BACKOFF_MS = [2_000, 4_000, 8_000, 15_000, 30_000] as const;
export const PAIR_CLAIM_POLL_MAX_ATTEMPTS = 12;
export const PAIR_CLAIM_POLL_MAX_DURATION_MS = 180_000;
export const VAULT_NAV_ORIGIN_COOLDOWN_MS = 8_000;
export const VAULT_NAV_GLOBAL_COOLDOWN_MS = 2_000;
const MAX_VAULT_NAV_COOLDOWN_ORIGINS = 128;

function loopbackTimeoutSignal(ms: number): AbortSignal | undefined {
  return typeof AbortSignal !== 'undefined' && typeof AbortSignal.timeout === 'function'
    ? AbortSignal.timeout(ms)
    : undefined;
}

export interface BlindFillPollOptions {
  bypassCooldown?: boolean;
  navigationTriggered?: boolean;
  nowMs?: number;
}

export interface BlindFillPollResult {
  ok: boolean;
  skipped?: boolean;
  reason?: string;
  hasPending?: boolean;
  pairingRequired?: boolean;
  boundOrigin?: string;
  filledFields?: string[];
  skippedFields?: string[];
  error?: string;
}

let signalRevision = 0;
let signalsHydrated = false;
let windowFocused = false;
let lastFocusedWindowId: number | null = null;
let userActive = false;
let pairClaimTimer: ReturnType<typeof setTimeout> | null = null;
let pairClaimPollAttempt = 0;
let pairClaimPollStartedAt = 0;
let pairClaimPollGeneration = 0;
let lastActiveTabReportKey = '';
let lastActiveTabReportAt = 0;
let activeTabOfflineUntil = 0;
let vaultGrantsOfflineUntil = 0;
let vaultNavGlobalCooldownUntil = 0;
const vaultNavOriginCooldownUntil = /* @__PURE__ */ new Map<string, number>();
const pendingBlindFillInFlight = /* @__PURE__ */ new Map<string, Promise<BlindFillPollResult>>();

function setVaultNavOriginCooldown(origin: string, untilMs: number, nowMs: number): void {
  vaultNavOriginCooldownUntil.delete(origin);
  if (vaultNavOriginCooldownUntil.size >= MAX_VAULT_NAV_COOLDOWN_ORIGINS) {
    for (const [key, exp] of vaultNavOriginCooldownUntil) {
      if (exp <= nowMs) vaultNavOriginCooldownUntil.delete(key);
    }
  }
  while (vaultNavOriginCooldownUntil.size >= MAX_VAULT_NAV_COOLDOWN_ORIGINS) {
    const oldest = vaultNavOriginCooldownUntil.keys().next().value;
    if (oldest === undefined) break;
    vaultNavOriginCooldownUntil.delete(oldest);
  }
  vaultNavOriginCooldownUntil.set(origin, untilMs);
}

function getVaultNavCooldownReason(
  origin: string,
  nowMs: number,
): 'nav_origin_cooldown' | 'nav_global_cooldown' | null {
  const originUntil = vaultNavOriginCooldownUntil.get(origin);
  if (originUntil !== undefined) {
    if (nowMs < originUntil) return 'nav_origin_cooldown';
    vaultNavOriginCooldownUntil.delete(origin);
  }
  if (nowMs < vaultNavGlobalCooldownUntil) {
    return 'nav_global_cooldown';
  }
  return null;
}

export function clearVaultNavPullCooldown(origin?: string): void {
  vaultNavGlobalCooldownUntil = 0;
  if (origin) {
    vaultNavOriginCooldownUntil.delete(origin);
  } else {
    vaultNavOriginCooldownUntil.clear();
  }
}

function resetAllVaultGrantCooldowns(): void {
  vaultGrantsOfflineUntil = 0;
  vaultNavGlobalCooldownUntil = 0;
  vaultNavOriginCooldownUntil.clear();
}

function isWorkbenchHubOrigin(origin: string, configuredHubUrl?: string): boolean {
  if (!origin) return false;
  if (
    origin === 'http://127.0.0.1:8765' ||
    origin === 'http://localhost:8765' ||
    origin === 'http://[::1]:8765' ||
    origin === 'http://127.0.0.1:8741' ||
    origin === 'http://localhost:8741' ||
    origin === 'http://[::1]:8741'
  ) {
    return true;
  }
  if (configuredHubUrl) {
    return hubEndpoints(configuredHubUrl).includes(origin);
  }
  return false;
}

export function resetActiveTabStateForTest(): void {
  lastActiveTabReportKey = '';
  lastActiveTabReportAt = 0;
  activeTabOfflineUntil = 0;
  windowFocused = true;
  lastFocusedWindowId = null;
}

export function resetVaultGrantPollStateForTest(): void {
  resetAllVaultGrantCooldowns();
  pendingBlindFillInFlight.clear();
  if (pairClaimTimer) {
    clearTimeout(pairClaimTimer);
    pairClaimTimer = null;
  }
  pairClaimPollAttempt = 0;
  pairClaimPollStartedAt = 0;
  pairClaimPollGeneration += 1;
}

export function getPairClaimPollStateForTest(): { active: boolean; attempts: number; startedAt: number } {
  return {
    active: pairClaimTimer !== null,
    attempts: pairClaimPollAttempt,
    startedAt: pairClaimPollStartedAt,
  };
}

function vaultExtensionHeaders(settings: ExtensionSettings): Record<string, string> {
  const headers: Record<string, string> = { 'Content-Type': 'application/json' };
  const extTok = (settings.vaultExtensionToken || '').trim();
  if (extTok) {
    headers['X-RawMemory-Extension-Token'] = extTok;
  }
  return headers;
}

async function clearPairClaimPoll(): Promise<void> {
  pairClaimPollGeneration += 1;
  pairClaimPollAttempt = 0;
  pairClaimPollStartedAt = 0;
  if (pairClaimTimer) {
    clearTimeout(pairClaimTimer);
    pairClaimTimer = null;
  }
  await chrome.alarms.clear(PAIR_CLAIM_ALARM).catch(() => {});
}

async function tryClaimPendingPair(): Promise<{ ok: boolean; status: string; error?: string }> {
  const res = await pairingStore.claim({
    onPaired: async (token) => {
      await saveSettings({ vaultExtensionToken: token });
      resetAllVaultGrantCooldowns();
    },
  });
  if (res.status !== 'pending' && res.status !== 'offline') {
    await clearPairClaimPoll();
  }
  return res;
}

async function schedulePairClaimPoll(opts: { reset?: boolean; nowMs?: number } = {}): Promise<void> {
  if (pairClaimTimer) {
    clearTimeout(pairClaimTimer);
    pairClaimTimer = null;
  }
  const now = typeof opts.nowMs === 'number' ? opts.nowMs : Date.now();
  if (opts.reset) {
    pairClaimPollGeneration += 1;
    pairClaimPollAttempt = 0;
    pairClaimPollStartedAt = now;
  } else if (pairClaimPollStartedAt === 0) {
    pairClaimPollStartedAt = now;
  }
  const gen = pairClaimPollGeneration;
  const pending = await pairingStore.load(now);
  if (gen !== pairClaimPollGeneration) {
    return;
  }
  if (!pending) {
    pairClaimPollAttempt = 0;
    pairClaimPollStartedAt = 0;
    await chrome.alarms.clear(PAIR_CLAIM_ALARM).catch(() => {});
    return;
  }
  const existingAlarm = await chrome.alarms.get(PAIR_CLAIM_ALARM).catch(() => null);
  if (gen !== pairClaimPollGeneration) {
    return;
  }
  if (!existingAlarm) {
    chrome.alarms.create(PAIR_CLAIM_ALARM, { delayInMinutes: 0.5, periodInMinutes: 0.5 });
  }
  const checkNow = typeof opts.nowMs === 'number' ? opts.nowMs : Date.now();
  const elapsedMs = Math.max(0, checkNow - pairClaimPollStartedAt);
  const delayMs = PAIR_CLAIM_POLL_BACKOFF_MS[Math.min(pairClaimPollAttempt, PAIR_CLAIM_POLL_BACKOFF_MS.length - 1)];
  if (
    pairClaimPollAttempt >= PAIR_CLAIM_POLL_MAX_ATTEMPTS ||
    elapsedMs >= PAIR_CLAIM_POLL_MAX_DURATION_MS ||
    elapsedMs + delayMs > PAIR_CLAIM_POLL_MAX_DURATION_MS
  ) {
    // Hard retry/duration cap reached: stop keeping the MV3 worker awake with setTimeout;
    // PAIR_CLAIM_ALARM and explicit user re-clicks handle pairing recovery thereafter.
    return;
  }
  pairClaimPollAttempt += 1;
  pairClaimTimer = setTimeout(() => {
    pairClaimTimer = null;
    if (gen !== pairClaimPollGeneration) return;
    void (async () => {
      const res = await tryClaimPendingPair();
      if (gen !== pairClaimPollGeneration) return;
      if (res.status === 'pending' || res.status === 'offline') {
        await schedulePairClaimPoll();
      }
    })().catch(() => {});
  }, delayMs);
}

async function ensureAlarm(): Promise<void> {
  const existing = await chrome.alarms.get(FLUSH_ALARM).catch(() => null);
  if (!existing) {
    chrome.alarms.create(FLUSH_ALARM, { periodInMinutes: 1 });
  }
  chrome.idle.setDetectionInterval(60);
}

export function focusedTab(tab: chrome.tabs.Tab | undefined, windowId: number | null): boolean {
  return Boolean(tab?.active && !tab.incognito && windowId !== null && tab.windowId === windowId);
}

async function queryLiveSignalState(tab?: chrome.tabs.Tab) {
  const revision = signalRevision;
  try {
    const [win, idleState] = await Promise.all([
      chrome.windows.getLastFocused(), chrome.idle.queryState(60),
    ]);
    if (revision === signalRevision) {
      lastFocusedWindowId = win?.focused && !win.incognito && typeof win.id === 'number' ? win.id : null;
      windowFocused = lastFocusedWindowId !== null;
      userActive = idleState === 'active';
      signalsHydrated = true;
    }
  } catch {
    if (revision === signalRevision) {
      lastFocusedWindowId = null;
      userActive = windowFocused = signalsHydrated = false;
    }
  }
  return { windowFocused: focusedTab(tab, lastFocusedWindowId), userActive };
}

async function loadSettings(): Promise<ExtensionSettings> {
  const res = await chrome.storage.local.get(SETTINGS_KEY);
  if (__READER_STORE__) return readerSettings(res[SETTINGS_KEY], await hasReaderAccess());
  return parseSettings(res[SETTINGS_KEY]) ?? { ...DEFAULT_SETTINGS, enabled: false };
}

type SettingsChange = Partial<ExtensionSettings> | ((current: ExtensionSettings) => Partial<ExtensionSettings>);
let settingsWrite: Promise<unknown> = Promise.resolve();

function saveSettings(change: SettingsChange): Promise<ExtensionSettings> {
  const step = settingsWrite.then(() => writeSettings(change));
  settingsWrite = step.catch(() => {});
  return step;
}

async function writeSettings(change: SettingsChange): Promise<ExtensionSettings> {
  const stored = (await chrome.storage.local.get(SETTINGS_KEY))[SETTINGS_KEY];
  const current = parseSettings(stored);
  if (__READER_STORE__ && !readerSettings(stored, await hasReaderAccess()).enabled) {
    throw new Error('Reading is not active');
  }
  const prior = current ?? { ...DEFAULT_SETTINGS, enabled: false };
  const patch = typeof change === 'function' ? change(prior) : change;
  if (patch.hubUrl !== undefined && !isLocalHubUrl(patch.hubUrl)) {
    throw new Error('Invalid local hub URL');
  }
  const next = parseSettings({ ...prior, ...patch });
  if (!next) throw new Error('Invalid browser capture settings');
  if (!current) {
    // Back up only before an explicit repair, never overwrite malformed data on read.
    await chrome.storage.local.set({ [SETTINGS_KEY + '.corrupt-' + Date.now()]: stored });
  }
  invalidateLeads();
  if (__READER_STORE__) {
    await chrome.storage.local.set({ [SETTINGS_KEY]: next });
    return next;
  } else {
    const policyChange = !!(patch.aiSites || patch.blockedDomains || patch.aiImages === false ||
      current?.hubUrl !== next.hubUrl || current?.enabled !== next.enabled);
    if (policyChange) {
      await pruneAi(next, !!patch.blockedDomains, { key: SETTINGS_KEY, previous: current });
    } else {
      await chrome.storage.local.set({ [SETTINGS_KEY]: next });
    }
    if (next.enabled && policyChange) void flushAi(loadSettings);
    await Promise.allSettled(histories.map(async worker => {
      if (!next.enabled || !next.aiSites?.includes(worker.site) || isAiDomainBlocked(siteHome(worker.site), next.blockedDomains)
        || current?.hubUrl !== next.hubUrl || (current?.aiImages && (!next.aiImages || !!patch.blockedDomains))) {
        try {
          await worker.sync.settingsChanged();
        } catch {
          await chrome.alarms?.clear?.(worker.alarm).catch(() => {});
        }
      }
    }));
    return next;
  }
}

function authHeaders(settings: ExtensionSettings): Record<string, string> {
  const headers: Record<string, string> = { 'Content-Type': 'application/json' };
  if (settings.ownerToken.trim()) {
    headers.Authorization = `Bearer ${settings.ownerToken.trim()}`;
  }
  return headers;
}

function hubAuthHeaders(settings: ExtensionSettings): Record<string, string> {
  const headers = authHeaders(settings);
  if (!__READER_STORE__) {
    const extTok = (settings.vaultExtensionToken || '').trim();
    if (extTok) {
      headers['X-RawMemory-Extension-Token'] = extTok;
    }
  }
  return headers;
}

async function checkEndpointHealth(baseUrl: string, fetchFn: typeof fetch = fetch, checkScope = false) {
  const clean = baseUrl.trim().replace(/\/$/, '');
  if (!isLocalHubUrl(clean)) return null;
  try {
    const resp = await fetchFn(`${clean}/api/v2/health`, {
      method: 'GET', redirect: 'error', credentials: 'omit', cache: 'no-store', signal: AbortSignal.timeout(2500),
    });
    let deviceBound = false;
    if (!__READER_STORE__ && checkScope && resp.ok && !resp.redirected) {
      try { deviceBound = (await resp.json())?.device_bound_supported === true; }
      catch { /* A legacy health response cannot authorize device-scoped delivery. */ }
    }
    return { ok: resp.ok, deviceBound };
  } catch {
    return null;
  }
}

async function resolveActiveHubUrl(settings: ExtensionSettings): Promise<string | null> {
  for (const endpoint of hubEndpoints(settings.hubUrl)) {
    if ((await checkEndpointHealth(endpoint))?.ok) return endpoint;
  }
  return null;
}

export async function reportActiveTabToHub(
  settings: ExtensionSettings,
  tabInfo: { url: string; title?: string; observedAtMs?: number },
  fetchFn: typeof fetch = fetch,
  opts: { bypassCooldown?: boolean; nowMs?: number } = {},
): Promise<{ ok: boolean; skipped?: boolean; reason?: string; payload?: ActiveTabReport; activeHubUrl?: string }> {
  if (!settings.enabled) {
    return { ok: false, skipped: true, reason: 'disabled' };
  }
  if (!(settings.vaultExtensionToken || '').trim()) {
    return { ok: false, skipped: true, reason: 'unpaired' };
  }
  const nowVal = typeof opts.nowMs === 'number' ? opts.nowMs : Date.now();
  if (!opts.bypassCooldown && nowVal < activeTabOfflineUntil) {
    return { ok: false, skipped: true, reason: 'offline_cooldown' };
  }
  if (!admissible(tabInfo.url, settings) || feedSite(tabInfo.url)) {
    return { ok: false, skipped: true, reason: 'blocked_or_invalid' };
  }
  const payload = sanitizeActiveTabPayload(tabInfo, settings.blockedDomains);
  if (!payload) {
    return { ok: false, skipped: true, reason: 'blocked_or_invalid' };
  }
  const endpoints = hubEndpoints(settings.hubUrl, true);
  for (const base of endpoints) {
    if (!isLocalHubUrl(base)) continue;
    try {
      const signal = loopbackTimeoutSignal(ACTIVE_TAB_FETCH_TIMEOUT_MS);
      const resp = await fetchFn(`${base}/api/v2/browser/active-tab`, {
        method: 'POST', redirect: 'error', credentials: 'omit',
        headers: vaultExtensionHeaders(settings),
        body: JSON.stringify(payload),
        ...(signal ? { signal } : {}),
      });
      if (resp.ok) {
        activeTabOfflineUntil = 0;
        return { ok: true, payload, activeHubUrl: base };
      }
      if (resp.status === 403) {
        activeTabOfflineUntil = nowVal + ACTIVE_TAB_OFFLINE_COOLDOWN_MS;
        return { ok: false, reason: 'pairing_rejected', payload };
      }
    } catch {
      // Ephemeral telemetry: never spool active-tab reports to disk
    }
  }
  activeTabOfflineUntil = nowVal + ACTIVE_TAB_OFFLINE_COOLDOWN_MS;
  return { ok: false, reason: 'offline', payload };
}

export async function handleReportActiveTabMessage(
  msg: Record<string, unknown> | undefined,
  sender: {
    tab?: { url?: string; title?: string; incognito?: boolean; active?: boolean; windowId?: number };
  },
  opts: {
    settings?: ExtensionSettings;
    fetchFn?: typeof fetch;
    nowMs?: number;
    focusedWindowId?: number | null;
    isWindowFocused?: boolean;
  } = {},
): Promise<{ ok: boolean; skipped?: boolean; reason?: string; payload?: ActiveTabReport; activeHubUrl?: string }> {
  if (sender.tab?.incognito || !sender.tab?.active || !sender.tab.url) {
    return { ok: false, skipped: true, reason: 'inactive_or_incognito' };
  }
  const hasExplicitFocus = opts.isWindowFocused !== undefined || opts.focusedWindowId !== undefined;
  if (!hasExplicitFocus && lastFocusedWindowId === null) {
    await queryLiveSignalState();
  }
  const effFocused = opts.isWindowFocused !== undefined ? opts.isWindowFocused : windowFocused;
  const effWinId = opts.focusedWindowId !== undefined ? opts.focusedWindowId : lastFocusedWindowId;
  if (!effFocused || (effWinId !== null && sender.tab.windowId !== effWinId)) {
    return { ok: false, skipped: true, reason: 'unfocused_window' };
  }
  // Strictly trust Chrome-owned `sender.tab.url` / `sender.tab.title` (NEVER untrusted `msg.url`),
  // and route through the 400ms dedup gate (explicit user `copy` bypasses offline cooldown).
  const isUserCopy = Boolean(msg?.isUserCopy);
  return reportChromeTabIfEligible(sender.tab, {
    force: isUserCopy,
    bypassCooldown: isUserCopy,
    settings: opts.settings,
    fetchFn: opts.fetchFn,
    nowMs: opts.nowMs,
  });
}

export async function reportChromeTabIfEligible(
  tab: { url?: string; title?: string; incognito?: boolean; active?: boolean; windowId?: number } | null | undefined,
  opts: { force?: boolean; bypassCooldown?: boolean; settings?: ExtensionSettings; fetchFn?: typeof fetch; nowMs?: number } = {},
): Promise<{ ok: boolean; skipped?: boolean; reason?: string; payload?: ActiveTabReport; activeHubUrl?: string }> {
  if (!tab || tab.incognito || !tab.url || tab.active === false) {
    return { ok: false, skipped: true, reason: 'inactive_or_incognito' };
  }
  const settings = opts.settings || (await loadSettings());
  if (!settings.enabled || !(settings.vaultExtensionToken || '').trim()) {
    return { ok: false, skipped: true, reason: settings.enabled ? 'unpaired' : 'disabled' };
  }
  const nowVal = typeof opts.nowMs === 'number' ? opts.nowMs : Date.now();
  const payload = sanitizeActiveTabPayload(
    { url: tab.url, title: tab.title, observedAtMs: nowVal },
    settings.blockedDomains,
  );
  if (!payload) {
    return { ok: false, skipped: true, reason: 'blocked_or_invalid' };
  }
  const dedupKey = `${payload.url}|${payload.title}`;
  if (!opts.force && dedupKey === lastActiveTabReportKey && nowVal - lastActiveTabReportAt < 400) {
    return { ok: false, skipped: true, reason: 'dedup_throttled' };
  }
  lastActiveTabReportKey = dedupKey;
  lastActiveTabReportAt = nowVal;
  return reportActiveTabToHub(
    settings,
    {
      url: tab.url,
      title: tab.title,
      observedAtMs: payload.observed_at_ms,
    },
    opts.fetchFn || fetch,
    { bypassCooldown: Boolean(opts.bypassCooldown), nowMs: nowVal },
  );
}

export function matchesSender(ev: BrowserRawEvent, sender: chrome.runtime.MessageSender): boolean {
  const tab = sender.tab;
  if (!tab || tab.incognito || sender.frameId !== 0 || !sender.url || !extractHttpOrigin(sender.url)) return false;
  try {
    if (sender.documentLifecycle && sender.documentLifecycle !== 'active') return false;
    if (ev.content.url !== ev.content.url_norm || ev.content.url !== ev.provenance.locator) return false;
    // Chromium keeps sender.url at the initial document URL after pushState
    // and hash navigation. Use the browser's current top-level tab URL only
    // for a live, identified document on the same origin.
    const current = tab.url || sender.url;
    if (pageRef(current) !== pageRef(sender.url) && (!sender.documentId
        || sender.documentLifecycle !== 'active'
        || extractHttpOrigin(current) !== extractHttpOrigin(sender.url))) return false;
    const expected = pageRef(current);
    const norm = canonicalizeUrl(current);
    return Boolean(expected
      && ev.source === 'browser' && ev.provenance.connector === 'browser-mv3'
      && ev.context.page_ref === expected
      && ev.content.url === (['content_note', 'page_activity', 'reading_progress', 'feed_view', 'feed_reaction', 'object_view', 'object_action', 'media_progress'].includes(ev.kind)
        ? norm.split('?')[0] : norm));
  } catch {
    return false;
  }
}

function allowed(settings: ExtensionSettings, ev: BrowserRawEvent) {
  return settings.enabled === true && mayDeliver(ev, settings);
}

// Reuse the alarm. Signal recent contact even when no page qualifies for capture.
// No identifiers, tab data, or pairing credentials. Never follow a redirect.
export async function reportPresence(settings: ExtensionSettings, fetchFn: typeof fetch = fetch) {
  const base = settings.hubUrl.trim().replace(/\/$/, '');
  if (settings.enabled && isLocalHub(base)) {
    await fetchFn(base + '/api/v2/health?client=browser-mv3', {
      method: 'GET', cache: 'no-store', credentials: 'omit', redirect: 'error',
      headers: { 'X-RawMemory-Client': 'browser-mv3' },
      signal: AbortSignal.timeout(3000),
    });
  }
}

export async function postBatchToHub(
  settings: ExtensionSettings,
  events: BrowserRawEvent[],
  fetchFn: typeof fetch = fetch,
  delivery?: EventSpool | 'retry',
  readCurrent?: () => Promise<ExtensionSettings>,
): Promise<BatchPostResult> {
  const actions = events.filter(canUndo);
  if (delivery && delivery !== 'retry' && actions.length) {
    const ids = actions.map(event => event.provenance.source_id);
    return await delivery.sendDirect(ids, submit =>
      sendBatch(settings, events, fetchFn, delivery, readCurrent, submit)) ??
      { ok: false, rejected: true, status: 'withdrawn' };
  }
  return sendBatch(settings, events, fetchFn, delivery, readCurrent);
}

async function sendBatch(
  settings: ExtensionSettings, events: BrowserRawEvent[], fetchFn: typeof fetch,
  delivery?: EventSpool | 'retry', readCurrent?: () => Promise<ExtensionSettings>, submit?: () => boolean,
): Promise<BatchPostResult> {
  const endpoints = hubEndpoints(settings.hubUrl);
  if (!endpoints.length) return { ok: false, rejected: true, status: 'invalid_endpoint' };
  // A failed fetch cannot distinguish an offline machine from a lost
  // acknowledgement. Probe reversible actions before marking their receipt.
  // A second endpoint may be a different version. Never reuse a scope check.
  const needsUndo = events.some(canUndo);
  const reversible = delivery && needsUndo;
  const scoped = !__READER_STORE__ && events.some(event => event.privacy?.device_bound === true);
  for (const base of endpoints) {
    if (!isLocalHubUrl(base)) continue;
    const health = reversible || scoped ? await checkEndpointHealth(base, fetchFn, scoped) : undefined;
    if (health === null) continue;
    let revoke: Record<string, string> = {};
    if (needsUndo) {
      try { revoke = await undoHeaders(); }
      catch { return { ok: false, status: 'not_sent' }; }
    }
    // Capture can be paused or an origin excluded while the probe is pending.
    // Keep retries queued and don't send credentials to a stale endpoint.
    if (!__READER_STORE__ && readCurrent && health) {
      const current = await readCurrent();
      if (current.hubUrl !== settings.hubUrl || current.ownerToken !== settings.ownerToken ||
          !events.every(event => allowed(current, event))) {
        return { ok: false, rejected: true, status: 'disabled' };
      }
    }
    let outgoing = events;
    if (delivery && delivery !== 'retry') {
      outgoing = [];
      for (const event of events) {
        const prior = await delivery.markPending(event.provenance.source_id);
        outgoing.push(keepPriorRestriction(event, prior));
      }
    }
    if (scoped && !health?.deviceBound) {
      // Restrict only the transport copy. A later retry may reach a newer Hub.
      outgoing = outgoing.map(event => {
        if (event.privacy?.device_bound !== true) return event;
        const privacy = { ...event.privacy, locked: true };
        if (privacy.tier !== 'redacted') privacy.tier = 'local_only';
        delete privacy.device_bound;
        return { ...event, privacy };
      });
    }
    if (__READER_STORE__) {
      const current = await loadSettings();
      if (!current.readerSession || current.readerSession !== settings.readerSession
          || !events.every(e => allowed(current, e))) {
        return { ok: false, rejected: true, status: 'disabled' };
      }
      for (const event of events) readerVisibility(event, current);
    }
    let resp: Response;
    try {
      if (submit && !submit()) return { ok: false, rejected: true, status: 'withdrawn' };
      resp = await fetchFn(base + '/api/v2/events/batch', {
        method: 'POST', redirect: 'manual', credentials: 'omit', signal: AbortSignal.timeout(8000),
        headers: { ...authHeaders(settings), ...revoke }, body: JSON.stringify({ events: outgoing }),
      });
    } catch (error) {
      // An elapsed request can already have committed on the first Hub.
      if (reversible || (error instanceof Error && error.name === 'TimeoutError')) {
        return { ok: false, status: 'unconfirmed' };
      }
      continue; // unreachable, never bypass a response from this server
    }
    if (!resp.ok) {
      return { ok: false, rejected: [400, 403, 409, 413, 422].includes(resp.status), status: 'http_' + resp.status };
    }
    const data = await resp.json().catch(() => null);
    const counts = ['created', 'updated', 'existing', 'deleted_skipped'].map(k => data?.[k] ?? 0);
    if (data?.ok === false || data?.error || !counts.every(v => Number.isSafeInteger(v) && v >= 0)
        || counts.reduce((a, b) => a + b, 0) !== events.length) {
      return { ok: false, status: 'unconfirmed' };
    }
    if (delivery === 'retry' && needsUndo) await rememberRetryDestination(events, base);
    if (counts[3]) return { ok: false, status: 'deleted_skipped', rejected: true };
    const eventId = data.event_id || data.event_ids?.[0] || data.event?.id || undefined;
    const status = counts[0] ? 'created' : counts[1] ? 'updated' : 'existing';
    return { ok: true, eventId, status, activeHubUrl: base };
  }
  return delivery === 'retry' && reversible ? { ok: false, status: 'not_sent' } : { ok: false };
}

export interface RevokeEventResult {
  ok: boolean;
  deleted: boolean;
  removedFromSpool: boolean;
  revokedOnHub: boolean;
  activeHubUrl?: string;
  rawId?: string;
  error?: string;
}

export async function revokeEventFromHub(params: {
  settings: ExtensionSettings;
  spool: EventSpool;
  sourceId: string;
  source?: string;
  connector?: string;
  activeHubUrl?: string;
  fetchFn?: typeof fetch;
}): Promise<RevokeEventResult> {
  const sourceId = (params.sourceId || '').trim();
  if (!sourceId) {
    return {
      ok: false,
      deleted: false,
      removedFromSpool: false,
      revokedOnHub: false,
      error: 'sourceId is required',
    };
  }
  const { removed: removedFromSpool, needsReceipt } = await params.spool.withdraw(sourceId);
  const fetchFn = params.fetchFn || fetch;
  const endpoints = hubEndpoints(params.settings.hubUrl);
  const active = await retryDestination(sourceId) || (params.activeHubUrl || '').trim().replace(/\/$/, '');
  if (endpoints.includes(active) && endpoints[0] !== active) endpoints.reverse();
  const payload = {
    source: params.source || 'browser',
    connector: params.connector || 'browser-mv3',
    source_id: sourceId,
  };
  let hubReachable = false;
  let denied = false;
  for (const base of endpoints) {
    if (!isLocalHubUrl(base) || (__READER_STORE__ && !['http://127.0.0.1:8765', 'http://127.0.0.1:8741'].includes(base))) continue;
    try {
      const resp = await fetchFn(`${base}/api/v2/events/revoke`, {
        method: 'POST', redirect: 'error', credentials: 'omit', signal: AbortSignal.timeout(8000),
        headers: { ...hubAuthHeaders(params.settings), ...(
          payload.source === 'browser' && payload.connector === 'browser-mv3'
            ? await undoHeaders().catch(() => ({})) : {}
        ) },
        body: JSON.stringify(payload),
      });
      if (resp.status === 401 || resp.status === 403) {
        denied = true;
        break;
      }
      if (resp.ok) {
        hubReachable = true;
        const data = (await resp.json().catch(() => ({}))) as {
          ok?: boolean;
          deleted?: boolean;
          id?: string;
          raw_id?: string;
        };
        const revokedOnHub = data.ok !== false && data.deleted === true;
        if (revokedOnHub) {
          return {
            ok: true,
            deleted: revokedOnHub || removedFromSpool,
            removedFromSpool,
            revokedOnHub,
            activeHubUrl: base,
            rawId: data.id || data.raw_id,
          };
        }
      }
    } catch {
      // Try next local endpoint
    }
  }
  if (removedFromSpool && !needsReceipt) {
    return {
      ok: true,
      deleted: removedFromSpool,
      removedFromSpool,
      revokedOnHub: false,
    };
  }
  return {
    ok: false,
    deleted: false,
    removedFromSpool,
    revokedOnHub: false,
    error: denied ? 'permission_denied' : hubReachable ? 'No deletion receipt' : 'Local Raw Memory hub is unreachable',
  };
}

export function buildFallbackActiveClipEvent(params: {
  url: string;
  title?: string;
  selectionText: string;
  capturedAt?: number;
  privacyTier?: ClipPrivacySetting;
}): BrowserRawEvent {
  const normUrl = canonicalizeUrl(params.url);
  const cleanedText = redactInlineSecrets(params.selectionText.trim()).slice(0, 12_000);
  const capturedAt = params.capturedAt ?? Date.now();
  const exHash = stableShortHash(`active_selection:${cleanedText}`);
  const visit = newVisitId();
  const titleBase = redactInlineSecrets(params.title || normUrl).trim().slice(0, 180);
  const event: BrowserRawEvent = {
    source: 'browser',
    kind: 'excerpt',
    t_start: capturedAt,
    t_end: capturedAt,
    actor: 'self',
    attention: 1.0,
    content: {
      title: `${titleBase} · 主动剪藏`.slice(0, 220),
      url: normUrl,
      url_norm: normUrl,
      text: `> ${cleanedText}`,
      summary: cleanedText.slice(0, 260),
      excerpts: [
        {
          text: cleanedText,
          kind: 'selection',
          captured_at: capturedAt,
        },
      ],
    },
    context: {
      ...captureContext(params.url, visit, 1), duration_source: 'unknown',
      action_source: 'extension_command', content_source: 'selection',
      content_observed_at_ms: capturedAt,
      dwell_ms: 0,
      scroll_depth: 0,
      curation_tier: 'pinned',
      extractor: 'dom_fallback',
      word_count: cleanedText.length,
      capture_trigger: 'active_selection',
    },
    provenance: {
      connector: 'browser-mv3',
      source_id: `mv3:${visit}#clip-${exHash}`,
      locator: normUrl,
    },
  };
  if (params.privacyTier === 'local_only' || params.privacyTier === 'shareable') {
    event.privacy = { tier: params.privacyTier };
  }
  return event;
}

async function confirmPageDeliveries(batch: BrowserRawEvent[]): Promise<void> {
  const pages = batch.filter(ev => ev.kind === 'page_read' && ev.context.visit_id);
  if (!pages.length) return;
  const tabs = await chrome.tabs.query({});
  for (const tab of tabs) {
    if (tab.id === undefined || tab.incognito || !tab.url || !extractHttpOrigin(tab.url)) continue;
    const ref = pageRef(tab.url);
    for (const page of pages) {
      if (ref !== page.context.page_ref) continue;
      void chrome.tabs.sendMessage(tab.id, {
        type: 'PAGE_DELIVERED', visit: page.context.visit_id, seq: page.context.capture_seq,
      }, { frameId: 0 }).catch(() => {});
    }
  }
}

function needsDeletionReceipt(result: BatchPostResult): boolean {
  return result.status === 'unconfirmed' || /^http_5/.test(result.status || '');
}

async function flushSpool(): Promise<{ sent: number; remaining: number }> {
  const settings = await loadSettings();
  return spool.flush(async (batch) => {
    const latest = await loadSettings();
    if (__READER_STORE__ && (!settings.readerSession || latest.readerSession !== settings.readerSession)) return 'not_sent';
    if (!batch.every(ev => allowed(latest, ev))) return 'not_sent';
    const result = await postBatchToHub(latest, batch, fetch, 'retry', loadSettings);
    if (result.ok) void confirmPageDeliveries(batch).catch(() => {});
    // Never report a tombstone as a confirmed snapshot.
    if (result.status === 'disabled' || result.status === 'invalid_endpoint') return 'not_sent';
    // A held queue or a per-item rejection is not a transport outage.
    if (result.ok) retryAfter = 0;
    else if (!result.rejected) retryAfter = Date.now() + 15_000;
    if (result.status === 'not_sent') return 'not_sent';
    if (needsDeletionReceipt(result)) return 'unconfirmed';
    if (result.status === 'deleted_skipped') return 'deleted';
    return result.rejected ? 'rejected' : result.ok;
  }, 25, ev => allowed(settings, ev));
}

// Small content-free summaries and page-scoped observations can outlive a tab.
// Persist the batch before replying, coalesce retries and avoid polling a down Hub.
let drainingObservations = false;
let needDrain = false;
let retryAfter = 0;
async function queueBatch(events: BrowserRawEvent[], settings: ExtensionSettings, uncertain = false) {
  if (!__READER_STORE__) return spool.enqueueWithReceipt(events, uncertain);
  // A response arriving after revocation must not refill the retry queue,
  // even when the user has since started a different consent session.
  return changeReader(async () => {
    const current = await loadSettings();
    if (!current.readerSession || current.readerSession !== settings.readerSession ||
        !events.every(event => allowed(current, event))) return undefined;
    for (const event of events) readerVisibility(event, current);
    return spool.enqueueWithReceipt(events, uncertain);
  });
}

async function queueObservations(events: BrowserRawEvent[], settings: ExtensionSettings) {
  if (!(await queueBatch(events, settings))?.retained) return;
  needDrain = true;
  if (drainingObservations || Date.now() < retryAfter) return;
  drainingObservations = true;
  void (async () => {
    try {
      do {
        needDrain = false;
        await flushSpool();
      } while (needDrain && Date.now() >= retryAfter);
    } finally { drainingObservations = false; }
  })().catch(() => {});
}

async function registerContextMenus() {
  if (typeof chrome === 'undefined' || !chrome.contextMenus) return;
  // Do not let late callbacks recreate menus after access was revoked.
  await new Promise<void>(resolve => chrome.contextMenus.removeAll(() => {
    void chrome.runtime.lastError;
    resolve();
  }));
  await Promise.all([new Promise<void>(resolve => {
    chrome.contextMenus.create({
      id: CONTEXT_MENU_NOTE_ID,
      title: 'Note · 对我有用',
      contexts: ['page', 'selection', 'link', 'image', 'video', 'audio'],
      documentUrlPatterns: ['http://*/*', 'https://*/*'],
    }, () => { void chrome.runtime.lastError; resolve(); });
  }), new Promise<void>(resolve => {
    chrome.contextMenus.create(
      {
        id: CONTEXT_MENU_CLIP_ID,
        title: '剪藏选中内容到 Raw Memory',
        contexts: ['selection'],
        documentUrlPatterns: ['http://*/*', 'https://*/*'],
      },
      () => {
        void chrome.runtime.lastError;
        resolve();
      },
    );
  })]);
}

async function flashClipBadge(tabId: number | undefined, ok: boolean | 'queued'): Promise<void> {
  if (tabId === undefined || typeof chrome === 'undefined' || !chrome.action) return;
  await chrome.action.setBadgeText({ tabId, text: ok === 'queued' ? '…' : ok ? '✓' : '!' }).catch(() => {});
  await chrome.action
    .setBadgeBackgroundColor({ tabId, color: ok === 'queued' ? '#b45309' : ok ? '#16a34a' : '#dc2626' })
    .catch(() => {});
  setTimeout(() => {
    if (typeof chrome !== 'undefined' && chrome.action?.setBadgeText) {
      void chrome.action.setBadgeText({ tabId, text: '' }).catch(() => {});
    }
  }, 2500);
}

export async function handleActiveSelectionClipCommand(
  tab: chrome.tabs.Tab | undefined,
  selectionTextOverride?: string,
): Promise<void> {
  if (!tab || tab.incognito || tab.id === undefined) return;
  const contentRes = await chrome.tabs
    .sendMessage(
      tab.id,
      {
        type: 'CLIP_SELECTION',
        selectionText: !__READER_STORE__ && tab.url && aiSite(tab.url) ? undefined : selectionTextOverride,
        pageUrl: tab.url,
      },
      { frameId: 0 },
    )
    .catch(() => null);
  if (contentRes) {
    // A failed response can follow a committed write. Never repeat the same
    // command under a new source ID just because its receipt is ambiguous.
    if (contentRes.ok !== true) await flashClipBadge(tab.id, false);
    return;
  }
  // Store builds require an authorized content script bound to the active consent session.
  if (__READER_STORE__) {
    await flashClipBadge(tab.id, false);
    return;
  }
  // Graceful fallback when content script is not loaded on the tab
  const fallbackText = (selectionTextOverride || '').trim();
  if (!fallbackText || !tab.url || !extractHttpOrigin(tab.url)) return;
  if (containsInlineSecret(fallbackText)) {
    await flashClipBadge(tab.id, false);
    return;
  }
  const settings = await loadSettings();
  if (!admissible(tab.url, settings) || feedSite(tab.url) || (!__READER_STORE__ && aiSite(tab.url))) return;
  const ev = buildFallbackActiveClipEvent({
    url: tab.url,
    title: tab.title,
    selectionText: fallbackText,
    privacyTier: settings.clipPrivacyTier || 'auto',
  });
  if (!allowed(settings, ev)) return;
  await attributeTab(ev, tab, undefined, settings.browserLabel);
  const postRes = await postBatchToHub(settings, [ev], fetch, spool, loadSettings);
  if (postRes.rejected) return flashClipBadge(tab.id, false);
  if (!postRes.ok) {
    const receipt = await queueBatch([ev], settings, needsDeletionReceipt(postRes)).catch(() => undefined);
    return flashClipBadge(tab.id, receipt?.retained ? 'queued' : false);
  }
  void flushSpool();
  await flashClipBadge(tab.id, true);
}

async function fetchRelated(url: string, tabId?: number): Promise<RelatedResponse> {
  const settings = await loadSettings();
  if (!settings.sidebarEnabled || !settings.vaultExtensionToken?.trim() || !admissible(url, settings) || feedSite(url)) {
    return { items: [], hubOnline: true };
  }
  const activeUrl = await resolveActiveHubUrl(settings);
  if (!activeUrl || !isLocalHubUrl(activeUrl)) {
    return { items: [], hubOnline: false };
  }
  try {
    const norm = canonicalizeUrl(url);
    const stillAllowed = async () => {
      const latest = await loadSettings();
      return latest.sidebarEnabled && admissible(url, latest) && latest.hubUrl === settings.hubUrl &&
        latest.vaultExtensionToken === settings.vaultExtensionToken && latest.ownerToken === settings.ownerToken;
    };
    if (!await stillAllowed()) return { items: [], hubOnline: true };
    const endpoint = `${activeUrl}/api/v2/related`;
    const signal = loopbackTimeoutSignal(RELATED_FETCH_TIMEOUT_MS);
    const resp = await fetch(endpoint, {
      method: 'POST',
      redirect: 'error',
      credentials: 'omit',
      headers: hubAuthHeaders(settings),
      body: JSON.stringify({ url: norm, limit: 10 }),
      ...(signal ? { signal } : {}),
    });
    if (!resp.ok) {
      return { items: [], hubOnline: false };
    }
    const data = (await resp.json()) as { items?: RelatedResponse['items'] };
    if (!await stillAllowed()) return { items: [], hubOnline: true };
    const items = data.items || [];
    if (tabId !== undefined) {
      void chrome.action
        .setBadgeText({ tabId, text: items.length > 0 ? String(Math.min(items.length, 99)) : '' })
        .catch(() => {});
      void chrome.action
        .setBadgeBackgroundColor({ tabId, color: '#2563eb' })
        .catch(() => {});
    }
    return { items, hubOnline: true };
  } catch {
    return { items: [], hubOnline: false };
  }
}

// Some browser layouts keep a deactivated tab visible. Send the old tab a
// negative signal too. After a worker restart, refresh that window once.
const activeByWindow = new Map<number, number>();
let broadcastGeneration = 0;
let globalBroadcast = 0;
const windowBroadcasts = new Map<number, number>();
export async function broadcastSignalState(changedWindow?: number): Promise<void> {
  const generation = ++broadcastGeneration;
  if (changedWindow === undefined) globalBroadcast = generation;
  else windowBroadcasts.set(changedWindow, generation);
  const previous = changedWindow === undefined ? undefined : activeByWindow.get(changedWindow);
  const tabs = await chrome.tabs.query(changedWindow === undefined
    ? { active: true } : { windowId: changedWindow, ...(previous === undefined ? {} : { active: true }) });
  if (previous !== undefined && !tabs.some(t => t.id === previous)) {
    const old = await chrome.tabs.get(previous).catch(() => null);
    if (old && old.windowId === changedWindow) tabs.push(old);
  }
  // A slower activation may finish after a newer one in the same window.
  // Activations in unrelated windows must still deliver their negative signal.
  if (changedWindow === undefined ? generation !== globalBroadcast
    : generation !== windowBroadcasts.get(changedWindow) || generation < globalBroadcast) return;
  for (const tab of tabs) {
    // An activation in another window cannot cancel a pending blur here.
    if ((windowBroadcasts.get(tab.windowId) ?? 0) > generation) continue;
    if (tab.id !== undefined && !tab.incognito) {
      if (tab.active) activeByWindow.set(tab.windowId, tab.id);
      chrome.tabs
        .sendMessage(tab.id, {
          type: 'SIGNAL_STATE',
          windowFocused: focusedTab(tab, lastFocusedWindowId),
          userActive,
        })
        .catch(() => {});
    }
  }
}

if (typeof chrome !== 'undefined' && chrome.runtime?.onInstalled) {
  chrome.runtime.onInstalled.addListener(() => {
    void ensureAlarm();
    void loadSettings().then(s => reportPresence(s)).catch(() => {});
    if (__READER_STORE__) void reader.start().catch(() => {});
    else {
      void flushAi(loadSettings);
      registerContextMenus();
    }
  });
}

if (typeof chrome !== 'undefined' && chrome.runtime?.onStartup) {
  chrome.runtime.onStartup.addListener(() => {
    void ensureAlarm();
    void loadSettings().then(s => reportPresence(s)).catch(() => {});
    if (__READER_STORE__) void reader.start().catch(() => {});
    else {
      for (const worker of histories) void worker.startup().catch(() => {});
      void flushAi(loadSettings);
      registerContextMenus();
      void tryClaimPendingPair();
    }
  });
}

if (typeof chrome !== 'undefined' && chrome.contextMenus?.onClicked) {
  chrome.contextMenus.onClicked.addListener((info, tab) => {
    if (info.editable || info.frameId || !tab?.url || tab.incognito || tab.id === undefined ||
        info.pageUrl !== tab.url || !extractHttpOrigin(tab.url)) return;
    if (info.menuItemId === CONTEXT_MENU_NOTE_ID) {
      // No fallback to tab.title or the entire feed if the original document
      // is gone. Only its top frame knows which object was under the pointer.
      const tabId = tab.id;
      void chrome.tabs.sendMessage(tabId, {
        type: 'MARK_NOTE', pageUrl: info.pageUrl, selectionText: !__READER_STORE__ && aiSite(tab.url) ? undefined : info.selectionText,
      }, { frameId: 0 }).then(result => {
        // A queued Note already has a local receipt. A green badge would imply Hub delivery.
        if (!result?.spooled) return flashClipBadge(tabId, result?.ok === true);
      })
        .catch(() => flashClipBadge(tabId, false));
    } else if (info.menuItemId === CONTEXT_MENU_CLIP_ID) {
      void handleActiveSelectionClipCommand(tab, info.selectionText);
    }
  });
}

if (typeof chrome !== 'undefined' && chrome.commands?.onCommand) {
  chrome.commands.onCommand.addListener((command) => {
    if (command === 'clip-selection') {
      void chrome.tabs
        .query({ active: true, currentWindow: true })
        .then(([tab]) => handleActiveSelectionClipCommand(tab))
        .catch(() => {});
    }
  });
}

if (typeof chrome !== 'undefined' && chrome.alarms?.onAlarm) {
  chrome.alarms.onAlarm.addListener((alarm) => {
    const historyWorker = !__READER_STORE__ ? histories.find(w => w.alarm === alarm.name) : undefined;
    if (historyWorker) {
      void historyWorker.onAlarm().catch(() => {});
    } else if (alarm.name === FLUSH_ALARM) {
      void loadSettings().then(s => reportPresence(s)).catch(() => {});
      void flushSpool();
      if (!__READER_STORE__) {
        void flushAi(loadSettings);
        void tryClaimPendingPair();
      }
    } else if (!__READER_STORE__ && alarm.name === PAIR_CLAIM_ALARM) {
      void tryClaimPendingPair();
    }
  });
}

export async function handleWindowFocusChanged(windowId: number): Promise<void> {
  const wasFocused = windowFocused;
  const revision = ++signalRevision;
  if (windowId === chrome.windows.WINDOW_ID_NONE) {
    windowFocused = false;
    lastFocusedWindowId = null;
    const idleState = await chrome.idle?.queryState?.(60).catch(() => null);
    if (revision !== signalRevision) return;
    if (idleState !== null && idleState !== undefined) {
      userActive = idleState === 'active';
      signalsHydrated = true;
    }
    await broadcastSignalState();
    return;
  }
  const winPromise = typeof chrome.windows?.get === 'function'
    ? chrome.windows.get(windowId).catch(() => null)
    : chrome.windows?.getLastFocused?.().catch(() => null);
  const [win, idleState] = await Promise.all([
    winPromise ?? Promise.resolve(null),
    chrome.idle?.queryState?.(60).catch(() => null) ?? Promise.resolve(null),
  ]);
  if (revision !== signalRevision) return;
  const eligibleWindow = Boolean(
    win &&
    !win.incognito &&
    (typeof win.id !== 'number' || win.id === windowId || typeof chrome.windows?.get !== 'function'),
  );
  windowFocused = eligibleWindow;
  lastFocusedWindowId = eligibleWindow ? windowId : null;
  if (!__READER_STORE__ && !wasFocused && eligibleWindow) {
    // User may have returned from Raw Memory.app / Touch ID vault approval sheet.
    clearVaultNavPullCooldown();
  }
  if (idleState !== null && idleState !== undefined) {
    userActive = idleState === 'active';
    signalsHydrated = true;
  }
  await broadcastSignalState();
  if (!__READER_STORE__ && eligibleWindow && lastFocusedWindowId !== null) {
    await chrome.tabs
      .query({ active: true, windowId: lastFocusedWindowId })
      .then(([tab]) => reportChromeTabIfEligible(tab, { force: true }))
      .catch(() => {});
  }
}

if (typeof chrome !== 'undefined' && chrome.windows?.onFocusChanged) {
  chrome.windows.onFocusChanged.addListener((windowId) => {
    void handleWindowFocusChanged(windowId);
  });
}

if (typeof chrome !== 'undefined' && chrome.tabs?.onActivated) {
  chrome.tabs.onActivated.addListener((activeInfo) => {
    void (async () => {
      await queryLiveSignalState();
      void broadcastSignalState(activeInfo.windowId);
      if (!__READER_STORE__ && windowFocused &&
          (lastFocusedWindowId === null || activeInfo.windowId === lastFocusedWindowId)) {
        const tab = await chrome.tabs.get(activeInfo.tabId).catch(() => null);
        if (tab) {
          const tabOrigin = extractHttpOrigin(tab.url);
          if (tabOrigin && isWorkbenchHubOrigin(tabOrigin)) {
            clearVaultNavPullCooldown();
          }
          await reportChromeTabIfEligible(tab, { force: true });
        }
      }
    })();
  });
}

if (typeof chrome !== 'undefined' && chrome.tabs?.onRemoved) {
  chrome.tabs.onRemoved.addListener((tabId) => {
    forgetTab(tabId);
    void releaseTabSourceId(tabId);
  });
  chrome.windows.onRemoved.addListener(id => {
    activeByWindow.delete(id);
    windowBroadcasts.delete(id);
  });
}

if (typeof chrome !== 'undefined' && chrome.tabs?.onUpdated) {
  chrome.tabs.onUpdated.addListener((tabId, changeInfo, tab) => {
    if (!changeInfo.url || tab.incognito) return;
    if (!/^https?:\/\//i.test(changeInfo.url)) return;
    chrome.tabs
      .sendMessage(tabId, {
        type: 'SPA_URL_CHANGED',
        url: changeInfo.url,
      })
      .catch(() => {});
  });
}

export async function handleIdleStateChanged(state: chrome.idle.IdleState): Promise<void> {
  const revision = ++signalRevision;
  userActive = state === 'active';
  const win = await chrome.windows?.getLastFocused?.().catch(() => null);
  if (revision !== signalRevision) return;
  lastFocusedWindowId = win?.focused && !win.incognito && typeof win.id === 'number' ? win.id : null;
  windowFocused = lastFocusedWindowId !== null;
  signalsHydrated = true;
  await broadcastSignalState();
}

if (typeof chrome !== 'undefined' && chrome.idle?.onStateChanged) {
  chrome.idle.onStateChanged.addListener((state) => {
    void handleIdleStateChanged(state);
  });
}

function extractHttpOrigin(rawUrl?: string): string {
  if (!rawUrl) return '';
  try {
    const parsed = new URL(rawUrl);
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
      return parsed.origin;
    }
  } catch {
    // ignore invalid URL
  }
  return '';
}

async function sendBoundFill(
  tabId: number, url: string, boundOrigin: string | undefined,
  fields: Record<string, unknown>, selectorMap: Record<string, string>,
): Promise<
  | { ok: true; filledFields?: string[]; skippedFields?: string[] }
  | { ok: false; error: string }
> {
  if (typeof boundOrigin !== 'string' || !boundOrigin || boundOrigin !== extractHttpOrigin(url)) {
    return { ok: false, error: 'Grant bound_origin mismatch' };
  }
  const current = await chrome.tabs.get(tabId).catch(() => null);
  if (!current?.active || current.incognito || current.pendingUrl || current.url !== url) {
    return { ok: false, error: 'Target tab navigated cross-origin or changed before blind fill' };
  }
  const fillRes = await chrome.tabs.sendMessage(tabId, {
    type: 'APPLY_BLIND_FILL',
    boundOrigin,
    expectedOrigin: boundOrigin,
    fields,
    selectorMap,
  }, { frameId: 0 }).catch(() => null);
  if (!fillRes) {
    return { ok: false, error: '页面已变更或暂时不可用，请回到授权页面重试' };
  }
  if (fillRes.ok === false) {
    return {
      ok: false,
      error: typeof fillRes.error === 'string' ? fillRes.error : 'Blind fill rejected by page origin check',
    };
  }
  return {
    ok: true,
    filledFields: Array.isArray(fillRes.filledFields) ? (fillRes.filledFields as string[]) : [],
    skippedFields: Array.isArray(fillRes.skippedFields) ? (fillRes.skippedFields as string[]) : [],
  };
}

export async function pollAndApplyPendingBlindFill(
  tabId: number,
  tabUrl: string,
  selectorMap: Record<string, string> = {},
  opts: BlindFillPollOptions = {},
): Promise<BlindFillPollResult> {
  const currentOrigin = extractHttpOrigin(tabUrl);
  if (!currentOrigin) {
    return { ok: false, error: 'Blind fill only supports http/https pages' };
  }
  const inFlightKey = `${tabId}|${currentOrigin}`;
  const existing = pendingBlindFillInFlight.get(inFlightKey);
  if (existing) {
    return existing;
  }
  const nowVal = typeof opts.nowMs === 'number' ? opts.nowMs : Date.now();
  if (!opts.bypassCooldown && nowVal < vaultGrantsOfflineUntil) {
    return {
      ok: false,
      skipped: true,
      reason: 'offline_cooldown',
      error: 'Local Raw Memory Workbench (:8765) is unreachable',
    };
  }
  if (opts.navigationTriggered && !opts.bypassCooldown) {
    const navCooldownReason = getVaultNavCooldownReason(currentOrigin, nowVal);
    if (navCooldownReason) {
      return {
        ok: true,
        skipped: true,
        reason: navCooldownReason,
        hasPending: false,
        boundOrigin: currentOrigin,
      };
    }
  }
  let task!: Promise<BlindFillPollResult>;
  task = Promise.resolve()
    .then(async (): Promise<BlindFillPollResult> => {
      let settings = await loadSettings();
      if (!(settings.vaultExtensionToken || '').trim()) {
        const claimed = await tryClaimPendingPair();
        if (claimed.status === 'paired') {
          settings = await loadSettings();
        }
      }
      if (!(settings.vaultExtensionToken || '').trim()) {
        return {
          ok: false,
          pairingRequired: true,
          error: '请先在插件弹窗点击「授权自动填表」完成一次绑定',
        };
      }
      const preTab = await chrome.tabs.get(tabId).catch(() => null);
      if (!preTab?.url || !preTab.active || preTab.pendingUrl || preTab.incognito || extractHttpOrigin(preTab.url) !== currentOrigin) {
        return { ok: false, error: 'Target tab navigated or became unavailable before blind fill' };
      }
      const endpoints = hubEndpoints(settings.hubUrl);
      let activeBase = '';
      interface PulledBlindGrantResponse {
        ok?: boolean;
        has_pending?: boolean;
        has_pending_grants?: boolean;
        pending_count?: number;
        pending_grants_count?: number;
        grant_id?: string;
        bound_origin?: string;
        fields?: Record<string, unknown>;
        detail?: string;
      }
      let pulled: PulledBlindGrantResponse | null = null;
      for (const base of endpoints) {
        if (!isLocalHubUrl(base)) continue;
        try {
          const signal = loopbackTimeoutSignal(VAULT_GRANTS_FETCH_TIMEOUT_MS);
          const resp = await fetch(`${base}/api/vault/grants/pull`, {
            method: 'POST', redirect: 'error', credentials: 'omit',
            headers: vaultExtensionHeaders(settings),
            body: JSON.stringify({ current_origin: currentOrigin, actor: 'mv3_blind_fill' }),
            ...(signal ? { signal } : {}),
          });
          if (resp.ok) {
            vaultGrantsOfflineUntil = 0;
            activeBase = base;
            pulled = (await resp.json().catch(() => ({}))) as PulledBlindGrantResponse;
            break;
          }
          if (resp.status === 403) {
            const failureNow = typeof opts.nowMs === 'number' ? opts.nowMs : Date.now();
            vaultGrantsOfflineUntil = failureNow + VAULT_GRANTS_OFFLINE_COOLDOWN_MS;
            const errData = (await resp.json().catch(() => ({}))) as { detail?: string };
            return {
              ok: false,
              pairingRequired: true,
              error: errData.detail || '插件尚未绑定或授权已失效，请重新点击「授权自动填表」',
            };
          }
        } catch {
          // Try next local endpoint
        }
      }
      if (!pulled) {
        const failureNow = typeof opts.nowMs === 'number' ? opts.nowMs : Date.now();
        vaultGrantsOfflineUntil = failureNow + VAULT_GRANTS_OFFLINE_COOLDOWN_MS;
        return { ok: false, error: 'Local Raw Memory Workbench (:8765) is unreachable' };
      }
      const hubSignalsPending =
        Boolean(pulled.has_pending) ||
        pulled.has_pending_grants === true ||
        (typeof pulled.pending_count === 'number' && pulled.pending_count > 0) ||
        (typeof pulled.pending_grants_count === 'number' && pulled.pending_grants_count > 0);
      if (!pulled.has_pending || !pulled.fields) {
        if (hubSignalsPending) {
          clearVaultNavPullCooldown();
        } else {
          const doneNow = typeof opts.nowMs === 'number' ? opts.nowMs : Date.now();
          setVaultNavOriginCooldown(currentOrigin, doneNow + VAULT_NAV_ORIGIN_COOLDOWN_MS, doneNow);
          vaultNavGlobalCooldownUntil = doneNow + VAULT_NAV_GLOBAL_COOLDOWN_MS;
        }
        return { ok: true, hasPending: false, boundOrigin: currentOrigin };
      }
      clearVaultNavPullCooldown();
      const fillRes = await sendBoundFill(tabId, tabUrl, pulled.bound_origin, pulled.fields, selectorMap);
      if (!fillRes.ok) {
        return { ok: false, error: fillRes.error };
      }
      const filledFields = fillRes.filledFields || [];
      const skippedFields = fillRes.skippedFields || [];
      if (pulled.grant_id && activeBase && isLocalHubUrl(activeBase)) {
        const receiptSignal = loopbackTimeoutSignal(VAULT_GRANTS_FETCH_TIMEOUT_MS);
        try {
          await fetch(`${activeBase}/api/vault/grants/receipt`, {
            method: 'POST', redirect: 'error', credentials: 'omit',
            headers: vaultExtensionHeaders(settings),
            body: JSON.stringify({
              grant_id: pulled.grant_id,
              bound_origin: pulled.bound_origin,
              filled_fields: filledFields,
              skipped_fields: skippedFields,
              actor: 'mv3_blind_fill',
            }),
            ...(receiptSignal ? { signal: receiptSignal } : {}),
          });
        } catch {
          // Best-effort bounded audit receipt; do not fail an already-applied blind fill.
        }
      }
      return {
        ok: true,
        hasPending: true,
        boundOrigin: pulled.bound_origin,
        filledFields,
        skippedFields,
      };
    })
    .finally(() => {
      if (pendingBlindFillInFlight.get(inFlightKey) === task) {
        pendingBlindFillInFlight.delete(inFlightKey);
      }
    });
  pendingBlindFillInFlight.set(inFlightKey, task);
  return task;
}

if (!__READER_STORE__ && typeof chrome !== 'undefined' && chrome.tabs?.onUpdated) {
  chrome.tabs.onUpdated.addListener((tabId, changeInfo, tab) => {
    if (!tab.active || tab.incognito || !tab.url) {
      return;
    }
    if (changeInfo.url || changeInfo.status === 'complete' || changeInfo.title) {
      void (async () => {
        if (lastFocusedWindowId === null) {
          await queryLiveSignalState();
        }
        if (windowFocused && (lastFocusedWindowId === null || tab.windowId === lastFocusedWindowId)) {
          await reportChromeTabIfEligible(tab, {
            force: Boolean(changeInfo.url || changeInfo.status === 'complete'),
          });
        }
      })();
    }
    if (changeInfo.status !== 'complete') {
      return;
    }
    const tabUrl = tab.url;
    const tabOrigin = extractHttpOrigin(tabUrl);
    if (!tabOrigin) {
      return;
    }
    if (isWorkbenchHubOrigin(tabOrigin)) {
      clearVaultNavPullCooldown();
      return;
    }
    const nowVal = Date.now();
    if (
      nowVal >= vaultGrantsOfflineUntil &&
      !getVaultNavCooldownReason(tabOrigin, nowVal) &&
      !pendingBlindFillInFlight.has(`${tabId}|${tabOrigin}`)
    ) {
      void loadSettings()
        .then((s) => {
          if (isWorkbenchHubOrigin(tabOrigin, s.hubUrl)) {
            clearVaultNavPullCooldown();
            return undefined;
          }
          if ((s.vaultExtensionToken || '').trim()) {
            return pollAndApplyPendingBlindFill(tabId, tabUrl, {}, { navigationTriggered: true });
          }
          return undefined;
        })
        .catch(() => {});
    }
  });
}

function isPrivilegedDesktopSender(sender: chrome.runtime.MessageSender): boolean {
  if (sender.tab || sender.frameId) return false;
  if (typeof chrome === 'undefined' || !chrome.runtime?.id || typeof chrome.runtime.getURL !== 'function') {
    return false;
  }
  if (!sender.id || sender.id !== chrome.runtime.id) return false;
  return sender.url === chrome.runtime.getURL('popup.html');
}

let ensuredAlarm = false;
if (typeof chrome !== 'undefined' && chrome.runtime?.onMessage) {
  chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  void (async () => {
    if (!ensuredAlarm) {
      ensuredAlarm = true;
      void ensureAlarm().catch(() => { ensuredAlarm = false; });
    }
    const isIncognito = Boolean(sender.tab?.incognito);
    let granted: ExtensionSettings | undefined;
    if (__READER_STORE__) {
      const popup = readerPopup(sender);
      if (msg?.type === 'READER_STATE') {
        if (popup) await reader.reconcileAccess();
        const settings = await loadSettings();
        const repair = popup && damaged((await chrome.storage.local.get(SETTINGS_KEY))[SETTINGS_KEY]);
        const enabled = settings.enabled && !isIncognito;
        sendResponse({ enabled, repair, readerSession: enabled && !popup ? settings.readerSession : undefined });
        return;
      }
      if (msg?.type === 'READER_REPAIR' && popup) {
        sendResponse({ ok: await reader.repair() });
        return;
      }
      if (msg?.type === 'READER_ENABLE' && popup) {
        // Chrome closes a toolbar popup before the native permission
        // dialog returns. Keep this gesture and its continuation together.
        const granted = await chrome.permissions.request({ origins: WEB_ORIGINS });
        if (!granted) {
          sendResponse({ ok: false, reason: 'permission_denied' });
          return;
        }
        const ok = await reader.enable(msg);
        if (ok) void loadSettings().then(s => reportPresence(s)).catch(() => {});
        sendResponse({ ok });
        return;
      }
      if (msg?.type === 'READER_DISABLE' && popup) {
        await reader.disable();
        sendResponse({ ok: true });
        return;
      }
      // Keep the original consent bound to this request even if a new one
      // starts while attribution, spooling or delivery is in progress.
      granted = await loadSettings();
      if (isIncognito || msg?.type === 'SAVE_CONFIG' ||
          (!popup && ['GET_STATUS', 'BLOCK_DOMAIN', 'FLUSH_SPOOL'].includes(msg?.type)) ||
          !activeReader(granted, popup, msg?.readerSession)) {
        sendResponse({ ok: false, reason: 'disabled' });
        return;
      }
    } else if (!isPrivilegedDesktopSender(sender) && ['GET_STATUS', 'SAVE_CONFIG', 'BLOCK_DOMAIN', 'FLUSH_SPOOL'].includes(msg?.type)) {
      sendResponse({ ok: false, error: 'forbidden' });
      return;
    }

    switch (msg?.type) {
      case 'NOTE_LINK': {
        sendResponse({ ok: noteLink(msg, sender, granted ?? await loadSettings()) });
        return;
      }
      case 'OBSERVATIONS': {
        const settings = granted ?? await loadSettings();
        const ok = await validateObservations(msg.events, sender, settings, matchesSender);
        if (ok) await queueObservations(msg.events, settings);
        sendResponse({ ok });
        return;
      }
      case 'BEGIN_VISIT': {
        const settings = granted ?? await loadSettings();
        const follow = await registerDocument(msg.visit, msg.page, sender, settings);
        if (follow) await queueObservations([follow], settings);
        sendResponse({ ok: true });
        return;
      }
      case 'GET_CONFIG': {
        const [settings, sig] = await Promise.all([granted ?? loadSettings(), queryLiveSignalState(sender.tab)]);
        if (sender.tab?.active && sender.tab.id !== undefined) {
          activeByWindow.set(sender.tab.windowId, sender.tab.id);
        }
        if (msg.visit && msg.page) {
          const follow = await registerDocument(msg.visit, msg.page, sender, settings);
          if (follow) await queueObservations([follow], settings);
        }
        sendResponse({
          settings: !__READER_STORE__ && !isPrivilegedDesktopSender(sender)
            ? { ...settings, ownerToken: '', vaultExtensionToken: '',
              sidebarEnabled: settings.sidebarEnabled && !!settings.vaultExtensionToken?.trim() }
            : settings,
          ...(!__READER_STORE__ ? { historyManaged: !!aiSite(sender.url || sender.tab?.url || '') && await historyManaged(sender.tab?.id) } : {}),
          windowFocused: sig.windowFocused,
          userActive: sig.userActive,
          incognito: isIncognito,
        });
        return;
      }
      case 'SAVE_CONFIG': {
        if (!__READER_STORE__ && msg.patch && typeof msg.patch === 'object'
            && ('vaultExtensionToken' in msg.patch || 'hubUrl' in msg.patch)) {
          resetAllVaultGrantCooldowns();
        }
        const settings = await saveSettings(msg.patch || {});
        sendResponse({ settings });
        return;
      }
      case 'BLOCK_DOMAIN': {
        const domain = extractDomain(String(msg.url || msg.domain || '')) || String(msg.domain || '').trim().toLowerCase();
        if (!domain) {
          sendResponse({ ok: false });
          return;
        }
        const settings = await (__READER_STORE__
          ? changeReader(async () => {
              const cur = await loadSettings();
              if (cur.readerSession !== granted?.readerSession) throw new Error('Reading scope changed');
              const set = new Set(cur.blockedDomains.map((d) => d.trim().toLowerCase()));
              if (msg.unblock) set.delete(domain);
              else set.add(domain);
              return saveSettings({ blockedDomains: Array.from(set).sort() });
            })
          : saveSettings((cur) => {
              const set = new Set(cur.blockedDomains.map((d) => d.trim().toLowerCase()));
              if (msg.unblock) set.delete(domain);
              else set.add(domain);
              return { blockedDomains: Array.from(set).sort() };
            }));
        sendResponse({ ok: true, domain, settings });
        return;
      }
      case 'INGEST_EVENT': {
        if (isIncognito) {
          sendResponse({ ok: false, reason: 'incognito_blocked' });
          return;
        }
        const settings = granted ?? await loadSettings();
        if (!settings.enabled) {
          sendResponse({ ok: false, reason: 'disabled' });
          return;
        }
        const ev = msg.event as BrowserRawEvent;
        if (!matchesSender(ev, sender)) {
          sendResponse({ ok: false, reason: 'url_mismatch' });
          return;
        }
        // A document still open across an upgrade can have stale settings.
        if (!__READER_STORE__ && settings.clipPrivacyTier === 'local_only' &&
            (ev.kind === 'excerpt' || ev.kind === 'page_pin' ||
              (ev.kind === 'page_read' && ev.context.curation_tier === 'auto_curated')) &&
            ev.privacy?.tier !== 'redacted') ev.privacy = { tier: 'local_only' };
        if (!allowed(settings, ev)) {
          sendResponse({ ok: false, reason: 'blocked_domain' });
          return;
        }
        const tabOrigin = extractHttpOrigin(sender.tab?.url || sender.url);
        await attributeTab(ev, sender.tab!, sender.documentId, settings.browserLabel);
        const postRes = await postBatchToHub(settings, [ev], fetch, spool, loadSettings);
        if (postRes.rejected) {
          sendResponse({ ok: false, reason: postRes.status });
          return;
        }
        if (!postRes.ok) {
          const receipt = await queueBatch([ev], settings, needsDeletionReceipt(postRes));
          if (!receipt) return sendResponse({ ok: false, reason: 'disabled' });
          if (!receipt.retained) return sendResponse({ ok: false, reason: 'not_queued' });
          await recordTabSourceId(ev, sender, tabOrigin);
          sendResponse({
            ok: false,
            spooled: true,
            queued: receipt.queued,
            sourceId: ev.provenance.source_id,
          });
          return;
        }
        await recordTabSourceId(ev, sender, tabOrigin);
        void flushSpool();
        sendResponse({
          ok: true,
          spooled: false,
          eventId: postRes.eventId,
          status: postRes.status,
          activeHubUrl: postRes.activeHubUrl,
          sourceId: ev.provenance.source_id,
        });
        return;
      }
      case 'REVOKE_EVENT': {
        const isPrivileged = __READER_STORE__ ? readerPopup(sender) : isPrivilegedDesktopSender(sender);
        const sourceId = String(msg.sourceId || msg.source_id || '').trim();
        if (!isPrivileged) {
          const tabUrl = sender.tab?.url;
          const tabOrigin = extractHttpOrigin(tabUrl);
          const senderExtOk = typeof chrome === 'undefined' || !chrome.runtime?.id || sender.id === chrome.runtime.id;
          if (
            isIncognito ||
            !senderExtOk ||
            !sender.tab ||
            sender.tab.id === undefined ||
            sender.frameId !== 0 ||
            !tabOrigin ||
            (sender.documentLifecycle && sender.documentLifecycle !== 'active') ||
            (sender.url && extractHttpOrigin(sender.url) !== tabOrigin) ||
            !await ownsTabSourceId(sender, sourceId, tabOrigin)
          ) {
            sendResponse({
              ok: false,
              deleted: false,
              removedFromSpool: false,
              revokedOnHub: false,
              error: 'forbidden',
            });
            return;
          }
        }
        const settings = granted ?? await loadSettings();
        const result = await revokeEventFromHub({
          settings,
          spool,
          sourceId,
          source: isPrivileged && typeof msg.source === 'string' ? msg.source : 'browser',
          connector: isPrivileged && typeof msg.connector === 'string' ? msg.connector : 'browser-mv3',
          activeHubUrl: typeof msg.activeHubUrl === 'string' ? msg.activeHubUrl : undefined,
        });
        if (result.deleted) {
          if (!isPrivileged) {
            await releaseTabSourceId(sender.tab?.id, sourceId);
          } else if (Number.isSafeInteger(msg.clipTabId)) {
            await releaseTabSourceId(msg.clipTabId, sourceId);
          }
        }
        if (result.deleted && Number.isSafeInteger(msg.clipTabId) && isPrivileged) {
          // A popup can close at any time. Update only the original document's
          // clip epoch after a confirmed withdrawal, without passing any text.
          await chrome.tabs.sendMessage(msg.clipTabId, {
            type: 'CLIP_REVOKED', sourceId,
          }, { frameId: 0 }).catch(() => {});
        }
        sendResponse(result);
        return;
      }
      case 'GET_STATUS': {
        if (!__READER_STORE__ && !isPrivilegedDesktopSender(sender)) {
          sendResponse({ ok: false, error: 'forbidden' });
          return;
        }
        const settings = granted ?? await loadSettings();
        const [activeHubUrl, queued] = await Promise.all([
          resolveActiveHubUrl(settings),
          spool.list(),
        ]);
        sendResponse({
          online: activeHubUrl !== null,
          activeHubUrl: activeHubUrl || settings.hubUrl,
          queuedCount: queued.length,
          heldCount: queued.filter(event => !allowed(settings, event)).length,
          ...(!__READER_STORE__ ? { aiQueue: await aiQueueStatus() } : {}),
          lostCount: await spool.lost(),
          settings,
        });
        return;
      }
      case 'FLUSH_SPOOL': {
        const result = await flushSpool();
        sendResponse(result);
        return;
      }
    }

    if (__READER_STORE__) sendResponse({ ok: false, error: 'unknown_message' });
    else await desktopMessage(msg, sender, sendResponse);
  })().catch(() => sendResponse({ ok: false, error: 'delivery_failed' }));
  return true;
});
}

// Only the desktop companion supports pairing, fill and active-tab lookup.
export async function desktopMessage(
  msg: Record<string, unknown>,
  sender: chrome.runtime.MessageSender,
  sendResponse: (response: unknown) => void,
) {
  const isIncognito = Boolean(sender.tab?.incognito);
  switch (msg?.type) {
    case 'AI_HISTORY_CONTROL':
    case 'AI_HISTORY_CHECK': {
      const worker = histories.find(w => w.site === (msg.site === undefined ? 'chatgpt' : msg.site));
      if (!worker) sendResponse({ ok: false, error: 'invalid' });
      else if (msg.type === 'AI_HISTORY_CONTROL') sendResponse(await worker.control(msg as Parameters<HistoryWorker['control']>[0], sender));
      else sendResponse(await worker.heartbeat(msg as Parameters<HistoryWorker['heartbeat']>[0], sender));
      return;
    }
    case 'SAVE_AI_TURNS': {
      if (await historyManaged(sender.tab?.id)) {
        sendResponse({ ok: false });
        return;
      }
      sendResponse(await acceptAi(msg.batch as Parameters<typeof acceptAi>[0], sender, loadSettings));
      return;
    }
    case 'CHECK_AI_CONNECTION': {
      if (!isPrivilegedDesktopSender(sender)) {
        sendResponse({ ok: false, error: 'forbidden' });
        return;
      }
      const { enabled, hubUrl } = await loadSettings();
      sendResponse({ base: hubUrl, state: enabled ? await probeAiReceiver(hubUrl) : 'off' });
      return;
    }
    case 'FLUSH_AI': {
      if (!isPrivilegedDesktopSender(sender)) {
        sendResponse({ ok: false, error: 'forbidden' });
        return;
      }
      await flushAi(loadSettings, true);
      sendResponse(await aiQueueStatus());
      return;
    }
    case 'REPORT_ACTIVE_TAB': {
      const res = await handleReportActiveTabMessage(
        msg as Record<string, unknown>,
        sender,
      );
      sendResponse(res);
      return;
    }
    case 'GET_RELATED': {
      if (isIncognito) {
        sendResponse({ items: [], hubOnline: true });
        return;
      }
      const tabUrl = sender.tab?.url;
      const tabOrigin = extractHttpOrigin(tabUrl);
      const senderExtOk = typeof chrome === 'undefined' || !chrome.runtime?.id || sender.id === chrome.runtime.id;
      if (
        !senderExtOk ||
        !sender.tab ||
        sender.frameId !== 0 ||
        !tabUrl ||
        !tabOrigin ||
        (sender.documentLifecycle && sender.documentLifecycle !== 'active') ||
        (sender.url && extractHttpOrigin(sender.url) !== tabOrigin) ||
        (typeof msg.url === 'string' && msg.url.trim() && extractHttpOrigin(msg.url) !== tabOrigin)
      ) {
        sendResponse({ ok: false, error: 'forbidden', items: [], hubOnline: false });
        return;
      }
      const related = await fetchRelated(tabUrl, sender.tab.id);
      sendResponse(related);
      return;
    }
    case 'VAULT_PAIR_STATUS': {
      if (!isPrivilegedDesktopSender(sender)) {
        sendResponse({ ok: false, error: 'forbidden' });
        return;
      }
      resetAllVaultGrantCooldowns();
      await tryClaimPendingPair();
      const [settings, pendingPair] = await Promise.all([loadSettings(), pairingStore.load()]);
      const endpoints = hubEndpoints(settings.hubUrl);
      interface PairStatusResp {
        paired?: boolean;
        matched_origin?: boolean;
        token_valid?: boolean;
        label?: string;
      }
      let pairInfo: PairStatusResp | null = null;
      for (const base of endpoints) {
        if (!isLocalHubUrl(base)) continue;
        try {
          const signal = loopbackTimeoutSignal(VAULT_PAIR_STATUS_TIMEOUT_MS);
          const resp = await fetch(`${base}/api/vault/extension/pair/status`, {
            method: 'POST', redirect: 'error', credentials: 'omit',
            headers: vaultExtensionHeaders(settings),
            body: '{}',
            ...(signal ? { signal } : {}),
          });
          if (resp.ok) {
            pairInfo = (await resp.json().catch(() => ({}))) as PairStatusResp;
            break;
          }
        } catch {
          // try next endpoint
        }
      }
      sendResponse({
        online: pairInfo !== null,
        paired: Boolean(pairInfo?.matched_origin && pairInfo?.token_valid),
        pending: Boolean(pendingPair),
      });
      return;
    }
    case 'VAULT_PAIR_START': {
      if (!isPrivilegedDesktopSender(sender)) {
        sendResponse({ ok: false, error: 'forbidden' });
        return;
      }
      resetAllVaultGrantCooldowns();
      const existingPending = await pairingStore.load();
      if (existingPending) {
        const claimed = await tryClaimPendingPair();
        if (claimed.status === 'paired') {
          sendResponse({ ok: true, alreadyPaired: true });
          return;
        }
        if (claimed.status === 'pending') {
          if (!isSafeLocalHubPageUrl(existingPending.approveUrl)) {
            await pairingStore.clear();
          } else {
            await schedulePairClaimPoll({ reset: true });
            await chrome.tabs.create({ url: existingPending.approveUrl }).catch(() => {});
            sendResponse({
              ok: true,
              pairId: existingPending.pairId,
              approveUrl: existingPending.approveUrl,
            });
            return;
          }
        }
      }
      const settings = await loadSettings();
      const endpoints = hubEndpoints(settings.hubUrl);
      let started: { pair_id?: string; approve_url?: string; baseUrl?: string } | null = null;
      for (const base of endpoints) {
        if (!isLocalHubUrl(base)) continue;
        try {
          const signal = loopbackTimeoutSignal(VAULT_PAIR_START_TIMEOUT_MS);
          const resp = await fetch(`${base}/api/vault/extension/pair/start`, {
            method: 'POST', redirect: 'error', credentials: 'omit',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ label: 'Read for Agent' }),
            ...(signal ? { signal } : {}),
          });
          if (resp.ok) {
            const data = (await resp.json().catch(() => ({}))) as { pair_id?: string; approve_url?: string };
            if (data.pair_id) {
              started = { ...data, baseUrl: base };
              break;
            }
          }
        } catch {
          // try next endpoint
        }
      }
      if (!started?.pair_id || !started.baseUrl || !isLocalHubUrl(started.baseUrl)) {
        sendResponse({ ok: false, error: '无法连接本地 Raw Memory Workbench (:8765)，请先打开 Raw Memory.app' });
        return;
      }
      if (started.approve_url && !isSafeLocalHubPageUrl(started.approve_url)) {
        sendResponse({ ok: false, error: 'Invalid approve_url from local Workbench' });
        return;
      }
      const approveUrl = `${started.baseUrl}/#/vault?pair=${encodeURIComponent(started.pair_id)}`;
      await pairingStore.save({
        pairId: started.pair_id,
        baseUrl: started.baseUrl,
        approveUrl,
        expiresAt: Date.now() + 300_000,
      });
      await schedulePairClaimPoll({ reset: true });
      await chrome.tabs.create({ url: approveUrl }).catch(() => {});
      sendResponse({ ok: true, pairId: started.pair_id, approveUrl });
      return;
    }
    case 'VAULT_POLL_PENDING_FILL': {
      if (!isPrivilegedDesktopSender(sender)) {
        sendResponse({ ok: false, error: 'forbidden' });
        return;
      }
      resetAllVaultGrantCooldowns();
      const targetTabId = typeof msg.tabId === 'number' ? msg.tabId : undefined;
      if (targetTabId === undefined) {
        sendResponse({ ok: false, error: 'No active tab to blind-fill' });
        return;
      }
      const tab = await chrome.tabs.get(targetTabId).catch(() => null);
      if (!tab?.url || !tab.active || tab.pendingUrl || tab.incognito || msg.pageUrl !== tab.url) {
        sendResponse({ ok: false, error: 'Target tab is unavailable or incognito' });
        return;
      }
      const selMap = msg.selectorMap && typeof msg.selectorMap === 'object'
        ? msg.selectorMap as Record<string, string> : {};
      const res = await pollAndApplyPendingBlindFill(targetTabId, tab.url, selMap, { bypassCooldown: true });
      sendResponse(res);
      return;
    }
    case 'VAULT_BLIND_FILL': {
      if (!isPrivilegedDesktopSender(sender)) {
        sendResponse({ ok: false, error: 'forbidden' });
        return;
      }
      resetAllVaultGrantCooldowns();
      const token = String(msg.grantToken || '').trim();
      if (!token) {
        sendResponse({ ok: false, error: 'grantToken is required' });
        return;
      }
      const targetTabId = typeof msg.tabId === 'number' ? msg.tabId : undefined;
      if (targetTabId === undefined) {
        sendResponse({ ok: false, error: 'No active tab to blind-fill' });
        return;
      }
      const tab = await chrome.tabs.get(targetTabId).catch(() => null);
      if (!tab?.url || !tab.active || tab.pendingUrl || tab.incognito || msg.pageUrl !== tab.url) {
        sendResponse({ ok: false, error: 'Target tab is unavailable or incognito' });
        return;
      }
      const currentOrigin = extractHttpOrigin(tab.url);
      if (!currentOrigin) {
        sendResponse({ ok: false, error: 'Blind fill only supports http/https pages' });
        return;
      }
      const settings = await loadSettings();
      const endpoints = hubEndpoints(settings.hubUrl);
      let redeemed: { ok?: boolean; fields?: Record<string, unknown>; bound_origin?: string; detail?: string } | null = null;
      for (const base of endpoints) {
        if (!isLocalHubUrl(base)) continue;
        try {
          const signal = loopbackTimeoutSignal(VAULT_REDEEM_FETCH_TIMEOUT_MS);
          const resp = await fetch(`${base}/api/vault/grants/redeem`, {
            method: 'POST', redirect: 'error', credentials: 'omit',
            headers: vaultExtensionHeaders(settings),
            body: JSON.stringify({
              grant_token: token,
              current_origin: currentOrigin,
              actor: 'mv3_blind_fill',
            }),
            ...(signal ? { signal } : {}),
          });
          const data = (await resp.json().catch(() => ({}))) as {
            ok?: boolean;
            fields?: Record<string, unknown>;
            bound_origin?: string;
            detail?: string;
          };
          if (resp.ok && data.ok && data.fields) {
            redeemed = data;
            break;
          }
          if (resp.status === 403 || resp.status === 404 || resp.status === 400) {
            sendResponse({ ok: false, error: data.detail || `Vault rejected grant (HTTP ${resp.status})` });
            return;
          }
        } catch {
          // Try next local endpoint
        }
      }
      if (!redeemed?.fields) {
        sendResponse({ ok: false, error: 'Local Raw Memory Workbench (:8765) is unreachable' });
        return;
      }
      const selectorMap = msg.selectorMap && typeof msg.selectorMap === 'object'
        ? msg.selectorMap as Record<string, string> : {};
      const fillRes = await sendBoundFill(targetTabId, tab.url, redeemed.bound_origin, redeemed.fields, selectorMap);
      if (!fillRes.ok) {
        sendResponse({ ok: false, error: fillRes.error });
        return;
      }
      sendResponse({
        ok: true,
        boundOrigin: redeemed.bound_origin,
        filledFields: fillRes.filledFields || [],
        skippedFields: fillRes.skippedFields || [],
      });
      return;
    }
    default:
      sendResponse({ ok: false, error: 'unknown_message' });
  }
}
