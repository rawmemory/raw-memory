import { aiSite } from './ai_sites';
import { monitorAiPage } from './ai_observer';
import { bindHistoryReader } from './ai_history_content';
import { PendingNavigation } from './navigation';
import { readerSettings, readerTab } from './store/policy';

let aiStatus: ReturnType<typeof monitorAiPage> | undefined;
/**
 * Content script:
 * 1. Drives 3-layer effective dwell timer (page visibility ∩ window focus ∩ chrome.idle)
 *    + scroll depth meter.
 * 2. Captures zero-friction implicit highlights (`selectionchange` held > 1.2s) and `copy`
 *    events as separate observations, independent of the page capture threshold.
 * 3. Samples default foreground reads at 10 seconds, then extracts clean Markdown once
 *    dwell >= minDwellMs or on excerpt / manual Pin. Send both to the MV3 worker for spooling.
 * 4. Handles SPA route changes cleanly (history.pushState / replaceState / popstate + fallback)
 *    and refreshes the non-intrusive Shadow-DOM Promnesia Contextual Sidebar.
 */

import { fillFieldsInDocument } from './blind_fill';
import { beginNoteFeedback, dismissNoteFeedback, NOTE_FEEDBACK_ID, type MenuPoint } from './note_feedback';
import { buildContentNote, noteAnchor, type NoteAnchor } from './content_note';
import { ReadingProgress, readingLength } from './reading';
import { readingPreview } from './reading_preview';
import { FeedObserver, isFeedSelection } from './feed';
import { ObjectObserver } from './object_observer';
import { eligibleObjectUrl } from './object_policy';
import { feedAllowed, feedSite } from './feed_recipe';
import { EffectiveDwellTracker } from './dwell';
import { buildActivity, captureContext, controlKind, newVisitId, pageRef, scrollProgress } from './page_evidence';
import { estimateArticle, extractPageArticle, extractPageArticleAsync, isExcludedContentNode, isExcludedInteractionNode, isExcludedSelection } from './extractor';
import {
  canonicalizeUrl,
  containsInlineSecret,
  extractDomain,
  isDomainBlocked,
  redactInlineSecrets,
  stableShortHash,
} from './sanitizer';
import { DEFAULT_SETTINGS, isLocalHubUrl, parseSettings } from './types';
import type {
  BrowserRawEvent,
  ClipPrivacySetting,
  ClipSelectionResult,
  ContentFormat,
  Excerpt,
  ExtensionSettings,
  ExtractorKind,
  PageLiveStatus, PageAction, ContentSource, ReadingBoundary,
  RelatedItem,
} from './types';

const SIDEBAR_HOST_ID = 'context-hub-contextual-sidebar-host';
const CLIP_TOAST_HOST_ID = 'context-hub-clip-toast-host';
const OWN_EXTENSION_HOST_IDS = new Set([SIDEBAR_HOST_ID, CLIP_TOAST_HOST_ID, NOTE_FEEDBACK_ID]);
const CLIP_TOAST_DURATION_MS = 8_000;
const MAX_ACTIVE_CLIP_CHARS = 12_000;
const SPA_DEBOUNCE_MS = 800;
const SPA_MAX_WAIT_MS = 4_000;
const SPA_SETTLEMENT_CHAR_TARGET = 600;
const MAX_UPGRADE_ATTEMPTS = 3;
const PREVIEW_DWELL_MS = 10_000;

let settings: ExtensionSettings | null = null;
let incognito = false;
let lastWindowFocused = false;
let lastUserActive = false;
let tracker = new EffectiveDwellTracker({ pageVisible: false, windowFocused: false, userActive: false });
let sessionKey = newVisitId();
let captureSeq = 0;
let highestQuarter = 0;
let lastForeground = 0;
let operationCount = 0;
let lastSource: ContentSource | undefined;
let wasTruncated = false;
let pageSpooled = false;
let pageSeq = 0;
let deliveredThrough = 0;
let currentUrl = window.location.href;
// A preview and a full capture share one source_id. Only a full capture
// satisfies the article gate or stops excerpt-triggered extraction.
let previewState: 'ready' | 'attempted' | 'pending' | 'saved' = 'ready';
let captured = false;
let capturedCharCount = 0;
let capturedHash = '';
let capturedExtractor: ExtractorKind | undefined;
let upgradeAttempts = 0;
let inFlightSession: string | null = null;
let lastExtractor: string | undefined;
let lastFormat: ContentFormat | undefined;
let lastWordCount: number | undefined;
let lastSkipReason: string | undefined;
let settlementWatcher: SpaSettlementWatcher | null = null;
let excerpts: Excerpt[] = [];
let selectionCount = 0;
let copyCount = 0;
let selectionTimer: number | null = null;
let lastSelectionText = '';
let relatedItems: RelatedItem[] = [];
let clipToastTimer: number | null = null;
let noteMenu: { anchor?: NoteAnchor; point: MenuPoint } | undefined;
const revokedClipEpochs = new Map<string, number>();

/**
 * Returns true when two URLs differ ONLY by an in-page document anchor (`#section`),
 * NOT by path/query or a hash-router SPA route (`#/path` or `#!/path`).
 */
export function isSameDocumentAnchorOnlyChange(prevUrl: string, nextUrl: string): boolean {
  if (prevUrl === nextUrl) return true;
  try {
    const a = new URL(prevUrl);
    const b = new URL(nextUrl);
    if (a.origin !== b.origin || a.pathname !== b.pathname || a.search !== b.search) {
      return false;
    }
    const isHashRoute = (hash: string): boolean => hash.startsWith('#/') || hash.startsWith('#!/');
    return !isHashRoute(a.hash) && !isHashRoute(b.hash);
  } catch {
    return false;
  }
}

export function shouldEmitMarkdownUpgrade(params: {
  captured: boolean;
  capturedCharCount: number;
  capturedHash: string;
  capturedExtractor?: ExtractorKind;
  nextMarkdown: string;
  nextExtractor: ExtractorKind;
  capturedSource?: ContentSource;
  nextSource?: ContentSource;
}): boolean {
  if (!params.captured) return true;
  const indirect = (s?: ContentSource) => s === 'metadata' || s === 'json_ld' || s === 'alternate_markdown';
  if (indirect(params.capturedSource) && params.nextSource === 'dom') return true;
  if (params.capturedSource === 'dom' && indirect(params.nextSource)) return false;
  const nextHash = stableShortHash(params.nextMarkdown);
  if (nextHash === params.capturedHash) return false;
  const nextLen = params.nextMarkdown.length;
  const upgradedToNative =
    params.nextExtractor === 'native_markdown' &&
    params.capturedExtractor !== 'native_markdown' &&
    nextLen >= Math.max(40, Math.round(params.capturedCharCount * 0.8));
  if (upgradedToNative) return true;
  return (
    params.capturedCharCount < SPA_SETTLEMENT_CHAR_TARGET &&
    nextLen >= Math.max(400, params.capturedCharCount * 2)
  );
}

function isMutationInsideOwnExtension(record: MutationRecord): boolean {
  let cur: Node | null = record.target;
  while (cur) {
    if (cur.nodeType === Node.ELEMENT_NODE && OWN_EXTENSION_HOST_IDS.has((cur as Element).id)) {
      return true;
    }
    cur = cur.parentNode;
  }
  return false;
}

export interface SpaSettlementOptions {
  debounceMs?: number;
  maxWaitMs?: number;
  shouldSchedule: () => boolean;
  isComplete: () => boolean;
  onUrlChanged?: (nextUrl: string) => void;
  onSettle: () => void;
  getUrl?: () => string;
}

/**
 * Bounded MutationObserver for SPA async main-content settlement:
 * - Debounces rapid DOM bursts by `debounceMs` (default 800ms)
 * - Caps total wait with `maxWaitMs` (default 4000ms) so live timers/spinners never starve capture
 * - Ignores mutations inside the extension's own Shadow-DOM hosts
 * - Detects main-world URL changes immediately upon DOM updates
 */
export class SpaSettlementWatcher {
  private observer: MutationObserver | null = null;
  private debounceTimer: ReturnType<typeof setTimeout> | null = null;
  private maxWaitTimer: ReturnType<typeof setTimeout> | null = null;
  private lastKnownUrl: string;
  private readonly debounceMs: number;
  private readonly maxWaitMs: number;
  private readonly opts: SpaSettlementOptions;

  constructor(opts: SpaSettlementOptions) {
    this.opts = opts;
    this.debounceMs = Math.max(50, opts.debounceMs ?? SPA_DEBOUNCE_MS);
    this.maxWaitMs = Math.max(this.debounceMs, opts.maxWaitMs ?? SPA_MAX_WAIT_MS);
    this.lastKnownUrl = opts.getUrl ? opts.getUrl() : window.location.href;
  }

  observe(root: Node | null | undefined): void {
    this.disconnect();
    if (typeof MutationObserver === 'undefined' || !root) return;
    this.lastKnownUrl = this.opts.getUrl ? this.opts.getUrl() : window.location.href;
    this.observer = new MutationObserver((records) => {
      const liveUrl = this.opts.getUrl ? this.opts.getUrl() : window.location.href;
      if (liveUrl && liveUrl !== this.lastKnownUrl) {
        const prev = this.lastKnownUrl;
        this.lastKnownUrl = liveUrl;
        if (!isSameDocumentAnchorOnlyChange(prev, liveUrl)) {
          this.clearTimers();
          this.opts.onUrlChanged?.(liveUrl);
          return;
        }
      }
      if (records.length > 0 && records.every(isMutationInsideOwnExtension)) {
        return;
      }
      if (this.opts.isComplete()) {
        this.disconnect();
        return;
      }
      if (!this.opts.shouldSchedule()) {
        return;
      }
      this.schedule();
    });
    this.observer.observe(root, { childList: true, subtree: true });
  }

  private schedule(): void {
    if (this.debounceTimer !== null) {
      clearTimeout(this.debounceTimer);
    }
    this.debounceTimer = setTimeout(() => {
      this.flush();
    }, this.debounceMs);

    if (this.maxWaitTimer === null) {
      this.maxWaitTimer = setTimeout(() => {
        this.flush();
      }, this.maxWaitMs);
    }
  }

  private flush(): void {
    this.clearTimers();
    if (this.opts.isComplete()) {
      this.disconnect();
      return;
    }
    this.opts.onSettle();
  }

  clearTimers(): void {
    if (this.debounceTimer !== null) {
      clearTimeout(this.debounceTimer);
      this.debounceTimer = null;
    }
    if (this.maxWaitTimer !== null) {
      clearTimeout(this.maxWaitTimer);
      this.maxWaitTimer = null;
    }
  }

  disconnect(): void {
    this.clearTimers();
    if (this.observer) {
      this.observer.disconnect();
      this.observer = null;
    }
  }
}

let progress = new ReadingProgress();
let objects: ObjectObserver | undefined;
let observer: FeedObserver | undefined;
let observationTimer: number | undefined;
let coverageTimer: number | undefined;
let tickTimer: number | undefined;
let lastTick = 0;
let estimateTimer: number | undefined;
let estimateIdle: number | undefined;
let estimateAttempted = false;
let lastScrollable = false;
const observations: BrowserRawEvent[] = [];

function pageRequest(message: object) {
  // An extension update invalidates existing pages. Chrome can throw before
  // returning a Promise, including inside a pagehide listener.
  try {
    return chrome.runtime.sendMessage(__READER_STORE__ ? { ...message, readerSession: readerTab.session } : message);
  } catch (error) {
    if (settings?.enabled && error instanceof Error && /extension context invalidated/i.test(error.message)) {
      settings = { ...settings, enabled: false };
      pause('hidden', Date.now(), true);
      removeSidebar();
      dismissNoteFeedback();
      removeClipToast();
    }
    return Promise.reject(error);
  }
}

function permitted(s: ExtensionSettings | null = settings, url = currentUrl) {
  if (__READER_STORE__ && (!readerTab.session || s?.readerSession !== readerTab.session)) return false;
  if (!s?.enabled || incognito || (!__READER_STORE__ && aiSite(url)) || isDomainBlocked(url, s.blockedDomains)) return false;
  const site = feedSite(url);
  return !site || (s.trackFeed !== false && feedAllowed(url, site));
}

function deliver() {
  window.clearTimeout(observationTimer);
  observationTimer = undefined;
  while (observations.length) {
    const events = observations.splice(0, 20);
    void pageRequest({ type: 'OBSERVATIONS', events }).catch(() => {});
  }
}

function collect(event: BrowserRawEvent) {
  observations.push(event);
  if (observations.length >= 16) deliver();
  else if (event.kind === 'feed_reaction' || event.kind === 'object_action') deliver();
  else if (observationTimer === undefined) observationTimer = window.setTimeout(deliver, 3500);
}

function measureViewport() {
  coverageTimer = undefined;
  if (!canObserve() || !settings?.trackReading || observer) return;
  const root = document.scrollingElement || document.documentElement;
  progress.sample(Date.now(), innerHeight, root.scrollHeight, scrollY);
}

function recordProgress(reason: ReadingBoundary, at: number) {
  if (!permitted() || settings?.trackReading === false) return;
  if (reason === 'checkpoint' && !progress.checkpointDue(tracker.getDwellMs(at))) return;
  const ev = progress.observe({ tracker, url: currentUrl, visit: sessionKey, nextSeq: () => ++captureSeq,
    at, reason, scrollable: lastScrollable && !observer });
  if (ev) collect(ev);
}

function pause(reason: ReadingBoundary, at = Date.now(), discard = false) {
  window.clearTimeout(tickTimer);
  window.clearTimeout(estimateTimer);
  if (estimateIdle !== undefined) window.cancelIdleCallback(estimateIdle);
  estimateIdle = undefined;
  window.clearTimeout(coverageTimer);
  settlementWatcher?.disconnect();
  if (selectionTimer !== null) window.clearTimeout(selectionTimer);
  if (tracker.isAllActive() && !discard) {
    if (at - lastTick > 15_000) { at = lastTick; reason = 'suspended'; }
    recordProgress(reason, at);
  }
  if (!settings?.trackObjects && objects) {
    // Keep unrelated progress in a mixed batch when this single switch changes.
    for (let i = observations.length - 1; i >= 0; i--) {
      if (observations[i].context.object_source) observations.splice(i, 1);
    }
  }
  objects?.close(at, discard || !settings?.trackObjects);
  objects = undefined;
  tracker.update({ windowFocused: false }, at);
  observer?.close(at, discard);
  observer = undefined;
  if (discard) observations.length = 0;
  deliver();
}

function resume() {
  if (!canObserve()) return;
  lastTick = Date.now();
  progress.resume(lastTick);
  const site = feedSite(currentUrl);
  if (site && typeof IntersectionObserver !== 'undefined' && document.body) {
    observer = new FeedObserver(site, {
      url: currentUrl, visit: sessionKey, seq: () => ++captureSeq,
      dwell: () => tracker.getDwellMs(), active: canObserve, emit: collect,
    });
  }
  if (!site && !objects && settings?.trackObjects && eligibleObjectUrl(currentUrl)
      && typeof IntersectionObserver !== 'undefined' && document.body) {
    objects = new ObjectObserver({
      url: currentUrl, visit: sessionKey, seq: () => ++captureSeq,
      dwell: () => tracker.getDwellMs(), emit: collect,
      active: () => canObserve() && (currentUrl === location.href || eligibleObjectUrl(location.href)),
    });
  }
  if (!site && !estimateAttempted && settings?.trackReading && !captured) {
    const sample = () => {
      estimateIdle = undefined;
      if (!canObserve() || captured || estimateAttempted) return;
      estimateAttempted = true;
      progress.estimate = estimateArticle(document);
    };
    estimateTimer = window.setTimeout(() => {
      if (window.requestIdleCallback) estimateIdle = window.requestIdleCallback(sample, { timeout: 1200 });
      else sample();
    }, 1200);
  }
  updateScrollDepth();
  scheduleTick(!site);
}

function previewEnabled() {
  return settings?.minDwellMs === DEFAULT_SETTINGS.minDwellMs && settings.trackReading !== false;
}

function scheduleTick(ordinaryPage: boolean) {
  // Align the existing foreground timer with both gates, including after a
  // pause. Never install a second polling loop or delay the 10s gate to 12s.
  let delay = 3000;
  if (ordinaryPage && !captured && previewEnabled()) {
    const dwell = tracker.getDwellMs();
    const gate = previewState === 'ready' && inFlightSession !== sessionKey && dwell < DEFAULT_SETTINGS.minDwellMs
      ? PREVIEW_DWELL_MS : DEFAULT_SETTINGS.minDwellMs;
    if (dwell < DEFAULT_SETTINGS.minDwellMs) delay = Math.max(1, Math.min(delay, gate - dwell));
  }
  tickTimer = window.setTimeout(tick, delay);
}

let failedExtractions = 0;
function tick() {
  if (!isSameDocumentAnchorOnlyChange(currentUrl, location.href)) {
    handleRouteChange(location.href, false);
    return;
  }
  if (!canObserve()) return;
  const now = Date.now();
  if (now - lastTick > 15_000 || now < lastTick) {
    // The renderer or machine slept. Do not bill that gap to this page.
    pause('suspended', lastTick);
    void synchronizeSignals();
    return;
  }
  lastTick = now;
  if (tracker.getDwellMs(now) - lastForeground >= 30_000) activity('foreground');
  recordProgress('checkpoint', now);
  observer?.checkpoint(now);
  objects?.checkpoint(now);
  const dwell = tracker.getDwellMs(now);
  const ordinaryPage = !feedSite(currentUrl);
  if (ordinaryPage && settings && dwell < settings.minDwellMs && dwell >= PREVIEW_DWELL_MS
      && previewEnabled() && previewState === 'ready' && !captured && inFlightSession !== sessionKey) {
    previewState = 'attempted';
    void emitPageEvent({ preview: true });
  } else if (ordinaryPage && settings && dwell >= settings.minDwellMs) {
    if (!captured && failedExtractions < 3 && inFlightSession !== sessionKey) {
      // Install only after the reading gate, during the bounded extraction window.
      if (!failedExtractions) installHydrationObserver();
      failedExtractions++;
      void emitPageEvent({ force: false });
      if (failedExtractions >= 3) settlementWatcher?.disconnect();
    } else if (captured && capturedCharCount < SPA_SETTLEMENT_CHAR_TARGET && upgradeAttempts < MAX_UPGRADE_ATTEMPTS) {
      void emitPageEvent({ force: false, allowUpgrade: true });
    }
  }
  scheduleTick(ordinaryPage);
}

const pendingNavigation = new PendingNavigation();

function observeLinkOrReaction(event: MouseEvent) {
  if (!event.isTrusted || !canObserve() || (event.button !== 0 && event.button !== 1)) return;
  const target = event.composedPath()[0];
  if (!(target instanceof Element)) return;
  const anchor = target.closest('a[href]');
  if (!observer && !objects && !anchor) return;
  // Decorative SVGs can be aria-hidden inside an otherwise visible control.
  const control = observer?.iconWrapper(target) ??
    (observer && target.closest('[role=menuitem]')) ??
    target.closest('a[href],button,[role=button],[role=link],[role=checkbox],[role=switch]') ?? target;
  if (target.closest('form,[contenteditable],[role=textbox]') || isExcludedInteractionNode(control)) return;
  const item = event.button === 0 || anchor ? observer?.intent(control, true)
    ?? objects?.intent(control, !!anchor && settings?.trackLinks !== false, event.button === 0) : undefined;
  if (observer && !item) return;
  if (!(anchor instanceof HTMLAnchorElement) || anchor.hasAttribute('download') || settings?.trackLinks === false) return;
  if (isDomainBlocked(anchor.href, settings?.blockedDomains)) return;
  const expanded = item && /^https?:[/][/]/.test(anchor.title) &&
    !isDomainBlocked(anchor.title, settings?.blockedDomains) ? pageRef(anchor.title) : undefined;
  const message = {
    type: 'NOTE_LINK', visit: sessionKey, page: pageRef(currentUrl), target: pageRef(anchor.href),
    item: item?.ref, viewSeq: item?.seq, expanded,
  };
  pendingNavigation.observe(event, () => {
    if (message.visit !== sessionKey || !settings?.enabled || settings.trackLinks === false || incognito) return;
    void pageRequest(message).catch(() => {});
  });
}

function canObserve(): boolean {
  return Boolean(settings?.enabled && !incognito && tracker.isAllActive()
    && document.visibilityState === 'visible'
    && isSameDocumentAnchorOnlyChange(currentUrl, window.location.href)
    // The current route is gated on entry and settings changes. Also check
    // the live fragment before a delayed hashchange listener runs.
    && (currentUrl === location.href || permitted(settings, location.href))
    && !isDomainBlocked(currentUrl, settings!.blockedDomains));
}

function scrollPosition(): number | null {
  const root = document.scrollingElement || document.documentElement;
  return scrollProgress(window.innerHeight, root.scrollHeight, window.scrollY);
}

function activity(action: PageAction): void {
  if (!settings?.recordActivity) return;
  const leaving = action === 'foreground' && tracker.isAllActive() && !incognito && settings.enabled
    && isSameDocumentAnchorOnlyChange(currentUrl, location.href)
    && !isDomainBlocked(currentUrl, settings.blockedDomains);
  if (!leaving && !canObserve()) return;
  const dwell = tracker.getDwellMs();
  if (action === 'foreground') {
    if (dwell - lastForeground < 1000) return;
    lastForeground = dwell;
  }
  const event = buildActivity({
    visit: sessionKey, seq: ++captureSeq, url: currentUrl, at: Date.now(), action,
    dwell, depth: tracker.getScrollDepth(), scrollable: scrollPosition() !== null,
  });
  operationCount++;
  void pageRequest({ type: 'INGEST_EVENT', event }).catch(() => {});
}

function updateScrollDepth(event?: Event): void {
  if (!canObserve() || (observer && !settings?.recordActivity)) return;
  const position = scrollPosition();
  lastScrollable = position !== null;
  if (position === null) return;
  if (!observer && settings?.trackReading !== false) {
    progress.moved(Date.now());
    window.clearTimeout(coverageTimer);
    coverageTimer = window.setTimeout(measureViewport, 650);
  }
  tracker.recordScrollDepth(position);
  const quarter = Math.floor(position * 4);
  if (event?.isTrusted && quarter > highestQuarter) activity('scroll');
  highestQuarter = Math.max(highestQuarter, quarter);
}

function getSelectionContextSnippet(sel: Selection | null): string | undefined {
  if (!sel || sel.rangeCount === 0) return undefined;
  const node = sel.anchorNode;
  if (!node || node.nodeType !== Node.TEXT_NODE || isExcludedSelection(sel)) return undefined;
  const parentText = (node.textContent || '').replace(/\s+/g, ' ').trim();
  if (parentText.length < 30) return undefined;
  return redactInlineSecrets(parentText).slice(0, 320);
}

export function buildExcerptEvent(params: {
  url: string;
  title: string;
  sessionKey: string;
  excerpt: Excerpt;
  seq?: number;
  dwellMs: number;
  scrollDepth: number;
  attention: number;
}): BrowserRawEvent {
  const normUrl = canonicalizeUrl(params.url);
  const parentSourceId = 'mv3:' + params.sessionKey;
  const exHash = stableShortHash(`${params.excerpt.kind}:${params.excerpt.text}`);
  const body = params.excerpt.context
    ? `> ${params.excerpt.text}\n\n上下文：${params.excerpt.context}`
    : `> ${params.excerpt.text}`;
  return {
    source: 'browser',
    kind: 'excerpt',
    t_start: params.excerpt.captured_at,
    t_end: params.excerpt.captured_at,
    actor: 'self',
    attention: Math.min(1, Number((params.attention + 0.2).toFixed(3))),
    content: {
      title: `${redactInlineSecrets(params.title)} · 划词摘录`.slice(0, 220),
      url: normUrl,
      url_norm: normUrl,
      text: body,
      summary: params.excerpt.text.slice(0, 260),
      excerpts: [params.excerpt],
    },
    context: {
      ...captureContext(params.url, params.sessionKey, params.seq ?? 1),
      content_source: 'selection', content_observed_at_ms: params.excerpt.captured_at,
      action_source: params.excerpt.kind === 'copy' ? 'trusted_event' : 'selection_observed',
      dwell_ms: Math.round(params.dwellMs),
      scroll_depth: params.scrollDepth,
      curation_tier: 'auto_curated',
      extractor: 'dom_fallback',
      word_count: params.excerpt.text.length,
      capture_trigger: params.excerpt.kind === 'copy' ? 'implicit_copy' : 'implicit_selection',
      parent_source_id: parentSourceId,
    },
    provenance: {
      connector: 'browser-mv3',
      source_id: `${parentSourceId}#ex-${params.seq ?? params.excerpt.captured_at}-${exHash}`,
      locator: normUrl,
    },
  };
}

export function buildActiveClipEvent(params: {
  url: string;
  title: string;
  sessionKey: string;
  text: string;
  capturedAt?: number;
  contextSnippet?: string;
  note?: string;
  dwellMs: number;
  scrollDepth: number;
  privacyTier?: ClipPrivacySetting;
  reclipEpoch?: number;
  seq?: number;
}): BrowserRawEvent {
  const normUrl = canonicalizeUrl(params.url);
  const cleanedText = redactInlineSecrets(params.text.trim()).slice(0, MAX_ACTIVE_CLIP_CHARS);
  const cleanNote = params.note ? redactInlineSecrets(params.note.trim()).slice(0, 1000) : undefined;
  const cleanContext = params.contextSnippet
    ? redactInlineSecrets(params.contextSnippet.trim()).slice(0, 320)
    : undefined;
  const capturedAt = params.capturedAt ?? Date.now();
  const parentSourceId = 'mv3:' + params.sessionKey;
  const exHash = stableShortHash(`active_selection:${cleanedText}`);
  const epochSuffix = params.reclipEpoch && params.reclipEpoch > 0 ? `-r${params.reclipEpoch}` : '';
  const excerpt: Excerpt = {
    text: cleanedText,
    kind: 'selection',
    captured_at: capturedAt,
    context: cleanContext,
  };
  const parts: string[] = [];
  if (cleanNote) {
    parts.push(`[用户批注] ${cleanNote}`);
  }
  parts.push(`> ${cleanedText}`);
  if (cleanContext && cleanContext !== cleanedText) {
    parts.push(`上下文：${cleanContext}`);
  }
  const event: BrowserRawEvent = {
    source: 'browser',
    kind: 'excerpt',
    t_start: capturedAt,
    t_end: capturedAt,
    actor: 'self',
    attention: 1.0,
    content: {
      title: `${redactInlineSecrets(params.title || normUrl).trim().slice(0, 180)} · 主动剪藏`.slice(0, 220),
      url: normUrl,
      url_norm: normUrl,
      text: parts.join('\n\n'),
      summary: (cleanNote || cleanedText).slice(0, 260),
      note: cleanNote,
      excerpts: [excerpt],
    },
    context: {
      ...captureContext(params.url, params.sessionKey, params.seq ?? 1),
      action_source: 'extension_command', content_source: 'selection', content_observed_at_ms: capturedAt,
      truncated: params.text.trim().length > MAX_ACTIVE_CLIP_CHARS,
      dwell_ms: Math.round(params.dwellMs),
      scroll_depth: params.scrollDepth,
      curation_tier: 'pinned',
      extractor: 'dom_fallback',
      word_count: cleanedText.length,
      capture_trigger: 'active_selection',
      parent_source_id: parentSourceId,
    },
    provenance: {
      connector: 'browser-mv3',
      source_id: `${parentSourceId}#clip-${exHash}${epochSuffix}`,
      locator: normUrl,
    },
  };
  if (params.privacyTier === 'local_only' || params.privacyTier === 'shareable') {
    event.privacy = { tier: params.privacyTier };
  }
  return event;
}

let visibleClip: string | undefined;
let clipRequest = 0;

export function recordClipUndo(sourceId: string): boolean {
  const prefix = 'mv3:' + sessionKey + '#clip-';
  if (typeof sourceId !== 'string' || !sourceId.startsWith(prefix)) return false;
  const match = /^([a-f0-9]{16})(?:-r([1-9]\d*))?$/.exec(sourceId.slice(prefix.length));
  if (!match) return false;
  const epoch = revokedClipEpochs.get(match[1]) || 0;
  if (Number(match[2] ?? 0) !== epoch) return false;
  revokedClipEpochs.set(match[1], epoch + 1);
  return true;
}

function removeClipToast(): void {
  visibleClip = undefined;
  if (clipToastTimer !== null) {
    window.clearTimeout(clipToastTimer);
    clipToastTimer = null;
  }
  document.getElementById(CLIP_TOAST_HOST_ID)?.remove();
}

function showClipToast(opts: {
  sourceId: string;
  spooled?: boolean;
  activeHubUrl?: string;
}): void {
  removeClipToast();
  visibleClip = opts.sourceId;
  const host = document.createElement('div');
  host.id = CLIP_TOAST_HOST_ID;
  host.style.position = 'fixed';
  host.style.right = '16px';
  host.style.bottom = '64px';
  host.style.zIndex = '2147483645';
  document.documentElement.appendChild(host);

  const shadow = host.attachShadow({ mode: 'open' });
  const style = document.createElement('style');
  style.textContent = `
    .toast {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      background: #141413;
      color: #faf9f6;
      border: 1px solid rgba(255,255,255,0.16);
      border-radius: 999px;
      padding: 8px 14px;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      font-size: 12.5px;
      font-weight: 500;
      box-shadow: 0 10px 28px rgba(0,0,0,0.28);
    }
    .dot {
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: ${opts.spooled ? '#f59e0b' : '#22c55e'};
      flex: 0 0 auto;
    }
    .sep {
      opacity: 0.45;
    }
    .undo-btn {
      background: transparent;
      border: none;
      color: #93c5fd;
      font-size: 12.5px;
      font-weight: 600;
      cursor: pointer;
      padding: 0 2px;
      font-family: inherit;
    }
    .undo-btn:hover {
      color: #bfdbfe;
      text-decoration: underline;
    }
    .undo-btn:disabled {
      opacity: 0.55;
      cursor: default;
      text-decoration: none;
    }
  `;

  const toast = document.createElement('div');
  toast.className = 'toast';
  const dot = document.createElement('span');
  dot.className = 'dot';
  const msgSpan = document.createElement('span');
  msgSpan.setAttribute('role', 'status');
  msgSpan.textContent = opts.spooled ? '已暂存离线队列' : '已剪藏到 Raw Memory';
  const sep = document.createElement('span');
  sep.className = 'sep';
  sep.textContent = '·';
  const undoBtn = document.createElement('button');
  undoBtn.type = 'button';
  undoBtn.className = 'undo-btn';
  undoBtn.textContent = '撤销';

  const retry = () => {
    if (!host.isConnected) return;
    undoBtn.disabled = false;
    undoBtn.textContent = '撤销失败 · 重试';
    clipToastTimer = window.setTimeout(removeClipToast, 4000);
  };
  undoBtn.addEventListener('click', (event) => {
    if (!event.isTrusted || !host.isConnected || undoBtn.disabled) return;
    if (clipToastTimer !== null) window.clearTimeout(clipToastTimer);
    clipToastTimer = null;
    undoBtn.disabled = true;
    undoBtn.textContent = '撤销中…';
    void pageRequest({
        type: 'REVOKE_EVENT',
        sourceId: opts.sourceId,
        activeHubUrl: opts.activeHubUrl,
      })
      .then((res) => {
        if (res?.ok === true && res.deleted === true) {
          recordClipUndo(opts.sourceId);
          if (!host.isConnected || visibleClip !== opts.sourceId) return;
          dot.style.background = '#a1a1aa';
          msgSpan.textContent = res.removedFromSpool && !res.revokedOnHub ? '已从待补传队列移除' : '已撤销剪藏';
          sep.remove();
          undoBtn.remove();
          if (clipToastTimer !== null) window.clearTimeout(clipToastTimer);
          clipToastTimer = window.setTimeout(() => removeClipToast(), 2_000);
        } else retry();
      })
      .catch(retry);
  });

  toast.append(dot, msgSpan, sep, undoBtn);
  shadow.append(style, toast);
  clipToastTimer = window.setTimeout(() => removeClipToast(), CLIP_TOAST_DURATION_MS);
}

async function markNote(pageUrl: string, selectionText?: string) {
  const menu = noteMenu;
  noteMenu = undefined;
  if (incognito || !settings || pageUrl !== location.href ||
      !isSameDocumentAnchorOnlyChange(currentUrl, location.href)) return { ok: false };

  const receipt = beginNoteFeedback(menu?.point, menu?.anchor?.target.deref());
  if (!permitted() || !permitted(settings, location.href)) {
    receipt.fail('此页未开启采集，未能标记');
    return { ok: false };
  }
  try {
    const event = buildContentNote(menu?.anchor, {
      visit: sessionKey, seq: ++captureSeq, dwell: tracker.getDwellMs(), depth: tracker.getScrollDepth(), selectionText,
    });
    const target = event?.context.note_target;
    if (!event || !target) {
      receipt.fail(feedSite(currentUrl) ? '请在单条帖子上右键标记' : '未能标记，请重新右键选择内容');
      return { ok: false };
    }
    const sourceId = event.provenance.source_id;
    const res = await pageRequest({ type: 'INGEST_EVENT', event });
    const queued = res?.spooled === true && res.queued > 0;
    if (res?.ok !== true && !queued) {
      receipt.fail('未能保存，请重试');
      return { ok: false };
    }
    const activeHubUrl = res.activeHubUrl;
    receipt.confirm(target, queued, async () => {
      const reply = await pageRequest({ type: 'REVOKE_EVENT', sourceId, activeHubUrl });
      return reply?.ok === true && reply.deleted === true;
    });
    return { ok: true, spooled: queued };
  } catch {
    receipt.fail('无法确认是否保存，请稍后查看');
    return { ok: false };
  }
}

async function refreshSettingsFromBackground(): Promise<boolean> {
  const cfg = await pageRequest({ type: 'GET_CONFIG' }).catch(() => null);
  if (cfg?.settings) {
    incognito = Boolean(cfg.incognito);
    if (incognito) return false;
    settings = cfg.settings as ExtensionSettings;
    lastWindowFocused = Boolean(cfg.windowFocused);
    lastUserActive = Boolean(cfg.userActive);
    return true;
  }
  return false;
}

export async function clipActiveSelection(
  selectionOverride?: string,
  note?: string,
  urlOverride?: string,
): Promise<ClipSelectionResult> {
  if (!urlOverride && window.location.href && window.location.href !== currentUrl) {
    handleRouteChange(window.location.href);
  }
  const targetUrl = urlOverride || currentUrl;
  const requestedSession = sessionKey;
  const request = ++clipRequest;
  const ready = await refreshSettingsFromBackground();
  if (incognito) {
    return { ok: false, reason: 'incognito_blocked', error: '无痕模式已禁止采集' };
  }
  if (!ready || !settings) {
    return { ok: false, reason: 'unavailable', error: '插件尚未就绪，请刷新页面重试' };
  }
  if (!settings.enabled) {
    return { ok: false, reason: 'disabled', error: '采集已暂停' };
  }
  if (!permitted(settings, targetUrl)) {
    return { ok: false, reason: 'blocked_domain', error: '当前域名受隐私防火墙保护' };
  }

  if (requestedSession !== sessionKey || (!urlOverride && !isSameDocumentAnchorOnlyChange(targetUrl, location.href))) {
    return { ok: false, reason: 'url_mismatch', error: '页面已变化，请重新选择' };
  }
  const domSel = window.getSelection();
  const site = feedSite(targetUrl);
  if (site && (!isFeedSelection(domSel, site) ||
      (selectionOverride && domSel?.toString().trim() !== selectionOverride.trim()))) {
    return { ok: false, reason: 'private_selection', error: '此站点仅采集单条信息流正文内的选区' };
  }
  if (isExcludedContentNode(document.activeElement) || (domSel?.rangeCount && isExcludedSelection(domSel))) {
    return { ok: false, reason: 'private_selection', error: '不采集表单及隐藏内容' };
  }
  const rawSelected =
    typeof selectionOverride === 'string' && selectionOverride.trim().length > 0
      ? selectionOverride.trim()
      : (domSel?.toString() || '').trim();
  if (!urlOverride && selectionOverride && rawSelected !== (domSel?.toString() || '').trim()) {
    return { ok: false, reason: 'selection_changed', error: '选区已变化，请重新选择' };
  }
  if (!rawSelected) {
    return { ok: false, reason: 'empty_selection', error: '当前页面没有选中的文本' };
  }

  const cleanedText = redactInlineSecrets(rawSelected).slice(0, MAX_ACTIVE_CLIP_CHARS);
  const exHash = stableShortHash(`active_selection:${cleanedText}`);
  const reclipEpoch = revokedClipEpochs.get(exHash) || 0;
  const event = buildActiveClipEvent({
    url: targetUrl,
    title: (document.title || targetUrl).trim().slice(0, 180),
    sessionKey,
    seq: ++captureSeq,
    text: rawSelected,
    contextSnippet: getSelectionContextSnippet(domSel),
    note,
    dwellMs: tracker.getDwellMs(),
    scrollDepth: tracker.getScrollDepth(),
    privacyTier: feedSite(targetUrl) ? 'local_only' : settings.clipPrivacyTier || 'auto',
    reclipEpoch,
  });

  // Manual clips have a separate privacy choice and can be undone. Never
  // copy them into the next automatic page payload.
  try {
    const resp = await pageRequest({ type: 'INGEST_EVENT', event });
    const queued = resp?.spooled === true && resp.queued > 0;
    const ok = resp?.ok === true || queued;
    if (ok && requestedSession === sessionKey && request === clipRequest &&
        (revokedClipEpochs.get(exHash) || 0) === reclipEpoch) {
      showClipToast({
        sourceId: event.provenance.source_id,
        spooled: queued,
        activeHubUrl: typeof resp?.activeHubUrl === 'string' ? resp.activeHubUrl : undefined,
      });
    }
    return {
      ok,
      spooled: queued,
      sourceId: event.provenance.source_id,
      eventId: typeof resp?.eventId === 'string' ? resp.eventId : undefined,
      status: typeof resp?.status === 'string' ? resp.status : undefined,
      activeHubUrl: typeof resp?.activeHubUrl === 'string' ? resp.activeHubUrl : undefined,
      textPreview: cleanedText.slice(0, 120),
      reason: typeof resp?.reason === 'string' ? resp.reason : undefined,
    };
  } catch {
    return { ok: false, error: '与扩展后台通信失败' };
  }
}

function captureExcerpt(rawText: string, kind: 'selection' | 'copy'): void {
  if (!canObserve() || isExcludedSelection(window.getSelection()) ||
      isExcludedContentNode(document.activeElement)) return;
  const site = feedSite(currentUrl);
  if (site && !isFeedSelection(window.getSelection(), site)) return;
  const cleaned = redactInlineSecrets(rawText.replace(/\s+/g, ' ').trim());
  if (cleaned.length < 18 || cleaned.length > 2000 || containsInlineSecret(rawText)) return;
  if (kind === 'selection') selectionCount += 1;
  if (kind === 'copy') copyCount += 1;
  const excerpt: Excerpt = {
    text: cleaned, kind, captured_at: Date.now(), context: getSelectionContextSnippet(window.getSelection()),
  };
  excerpts.push(excerpt);
  if (excerpts.length > 20) excerpts = excerpts.slice(-20);
  // Preserve the observation even if the page closes before dwell or extraction fails.
  const event = buildExcerptEvent({
    url: currentUrl, title: document.title || currentUrl, sessionKey, seq: ++captureSeq,
    excerpt, dwellMs: tracker.getDwellMs(), scrollDepth: tracker.getScrollDepth(),
    attention: tracker.computeAttention(Date.now(), true),
  });
  if (settings?.clipPrivacyTier === 'local_only' || feedSite(currentUrl)) event.privacy = { tier: 'local_only' };
  void pageRequest({ type: 'INGEST_EVENT', event }).catch(() => {});
  if (!captured && tracker.getDwellMs() >= 3000) void emitPageEvent({ force: true });
}

async function emitPageEvent(opts: {
  preview?: boolean;
  force?: boolean;
  pinned?: boolean;
  note?: string;
  allowUpgrade?: boolean;
  syncOnly?: boolean;
} = {}): Promise<{
  ok: boolean;
  spooled?: boolean;
  wordCount?: number;
  extractor?: string;
  format?: ContentFormat;
  reason?: string;
}> {
  const { preview = false, force = false, pinned = false, note, allowUpgrade = false, syncOnly = false } = opts;
  // Timeline views use individual, local-only items. Never archive the whole
  // scroll buffer (including preloaded posts or private panes) as an article.
  if (feedSite(currentUrl)) return { ok: false, reason: 'scoped_feed' };
  if (incognito || !settings || !settings.enabled) {
    lastSkipReason = incognito ? 'incognito' : 'disabled';
    return { ok: false, reason: lastSkipReason };
  }
  // Never extract current document under a stale URL after an already-completed SPA navigation
  if (
    window.location.href &&
    window.location.href !== currentUrl &&
    !isSameDocumentAnchorOnlyChange(currentUrl, window.location.href)
  ) {
    lastSkipReason = 'url_mismatch';
    return { ok: false, reason: lastSkipReason };
  }
  if (inFlightSession === sessionKey && !pinned) {
    return { ok: false, reason: 'in_flight' };
  }
  if (isDomainBlocked(currentUrl, settings.blockedDomains)) {
    lastSkipReason = 'blocked_domain';
    return { ok: false, reason: lastSkipReason };
  }

  const dwellMs = tracker.getDwellMs();
  if (!preview && !force && !pinned && dwellMs < settings.minDwellMs && excerpts.length === 0) {
    lastSkipReason = 'dwell_below_threshold';
    return { ok: false, reason: lastSkipReason };
  }

  if (captured && !pinned && allowUpgrade) {
    if (capturedCharCount >= SPA_SETTLEMENT_CHAR_TARGET || upgradeAttempts >= MAX_UPGRADE_ATTEMPTS) {
      settlementWatcher?.disconnect();
      return { ok: false, reason: 'already_captured' };
    }
    upgradeAttempts += 1;
  } else if (captured && !pinned && !force) {
    return { ok: false, reason: 'already_captured' };
  }

  const captureUrl = currentUrl;
  const captureSession = sessionKey;
  const seq = ++captureSeq;
  // The transport may still be pending when a copy or the full gate fires.
  // A higher sequence always wins, including offline and out-of-order delivery.
  if (!preview) inFlightSession = captureSession;
  try {
    const article = preview ? readingPreview(document, location.href) : syncOnly
      ? extractPageArticle(document, captureUrl)
      : await extractPageArticleAsync(document, captureUrl, {
          blockedDomains: settings.blockedDomains,
        });

    // Guard against route change occurring while async extraction (e.g. native Markdown fetch) was in flight
    if (
      !syncOnly &&
      (captureSession !== sessionKey ||
        captureUrl !== currentUrl ||
        (window.location.href &&
          window.location.href !== captureUrl &&
          !isSameDocumentAnchorOnlyChange(captureUrl, window.location.href)))
    ) {
      lastSkipReason = 'url_mismatch';
      return { ok: false, reason: lastSkipReason };
    }

    if (!article) return { ok: false, reason: 'no_preview' };
    // A login wall or disappearing SPA must not replace a readable sample
    // with an empty result or a description from a metadata tag.
    if (!pinned && (previewState === 'pending' || previewState === 'saved')
        && (article.markdown.length < 40 || article.contentSource === 'metadata')) {
      return { ok: false, reason: 'keep_preview' };
    }
    if (article.markdown.length < 40 && excerpts.length === 0 && !note) {
      lastSkipReason = 'content_too_short';
      return {
        ok: false,
        reason: lastSkipReason,
        wordCount: article.wordCount,
        extractor: article.extractor,
        format: article.format,
      };
    }

    if (!settings.enabled || isDomainBlocked(captureUrl, settings.blockedDomains)) return { ok: false, reason: 'disabled' };
    if (captured && !pinned && allowUpgrade) {
      const shouldUpgrade = shouldEmitMarkdownUpgrade({
        captured,
        capturedCharCount,
        capturedHash,
        capturedExtractor,
        capturedSource: lastSource,
        nextSource: article.contentSource,
        nextMarkdown: article.markdown,
        nextExtractor: article.extractor,
      });
      if (!shouldUpgrade) {
        if (upgradeAttempts >= MAX_UPGRADE_ATTEMPTS) settlementWatcher?.disconnect();
        return { ok: false, reason: 'already_captured' };
      }
    }

    const normUrl = canonicalizeUrl(captureUrl);
    const observedAt = Date.now();
    const bounds = tracker.getBounds(observedAt);
    const hasExcerpts = excerpts.length > 0;
    const cleanNote = note ? redactInlineSecrets(note.trim()).slice(0, 1000) : undefined;
    const parent = 'mv3:' + captureSession;
    const sourceId = pinned ? parent + '#pin-' + seq : parent;

    const bodyMarkdown = cleanNote
      ? `[用户批注] ${cleanNote}\n\n${article.markdown}`
      : article.markdown;

    const event: BrowserRawEvent = {
      source: 'browser',
      kind: pinned ? 'page_pin' : 'page_read',
      t_start: bounds.tStart,
      t_end: bounds.tEnd,
      actor: 'self',
      attention: pinned ? 1.0 : tracker.computeAttention(Date.now(), hasExcerpts),
      content: {
        title: redactInlineSecrets(article.title),
        url: normUrl,
        url_norm: normUrl,
        text: bodyMarkdown,
        format: article.format,
        summary: cleanNote || article.summary,
        author: article.author,
        site: article.site,
        note: cleanNote,
        // Excerpts are independently revocable observations, never a second copy.
      },
      context: {
        ...captureContext(captureUrl, captureSession, seq),
        content_source: article.contentSource,
        content_observed_at_ms: observedAt,
        ...(preview ? { capture_stage: 'preview' as const } : { original_chars: article.originalChars }),
        truncated: article.truncated,
        scrollable: scrollPosition() !== null,
        capture_trigger: pinned ? 'manual_pin' : force && hasExcerpts
          ? (excerpts.at(-1)?.kind === 'copy' ? 'implicit_copy' : 'implicit_selection') : 'implicit_dwell',
        ...(pinned ? { parent_source_id: parent, action_source: 'extension_command' as const } : {}),
        dwell_ms: Math.round(tracker.getDwellMs(observedAt)),
        scroll_depth: tracker.getScrollDepth(),
        curation_tier: pinned ? 'pinned' : hasExcerpts ? 'auto_curated' : 'raw',
        format: article.format,
        extractor: article.extractor,
        word_count: article.wordCount,
        ...readingLength(article.markdown),
        ...(article.markdownSourceUrl ? { markdown_source_url: article.markdownSourceUrl } : {}),
        interactions: {
          selection_count: selectionCount,
          copy_count: copyCount,
          highlight_count: selectionCount + copyCount,
        },
      },
      provenance: {
        connector: 'browser-mv3',
        source_id: sourceId,
        locator: normUrl,
      },
    };

    if (settings.clipPrivacyTier === 'local_only' && (hasExcerpts || pinned)) event.privacy = { tier: 'local_only' };
    if (preview) previewState = 'pending';
    const resp = await pageRequest({ type: 'INGEST_EVENT', event });
    const queued = resp?.spooled === true && resp.queued > 0;
    const ok = resp?.ok === true || queued;
    if (ok && captureSession === sessionKey && !pinned && seq > pageSeq) {
      pageSeq = seq;
      pageSpooled = queued && seq > deliveredThrough;
      previewState = preview ? 'saved' : 'attempted';
      captured = !preview;
      lastSource = article.contentSource;
      wasTruncated = article.truncated;
      lastExtractor = article.extractor;
      lastFormat = article.format;
      lastWordCount = article.wordCount;
      capturedCharCount = article.contentSource === 'metadata' || article.contentSource === 'json_ld'
        ? 0 : article.markdown.length;
      capturedHash = stableShortHash(article.markdown);
      capturedExtractor = article.extractor;
      lastSkipReason = undefined;
      if (capturedCharCount >= SPA_SETTLEMENT_CHAR_TARGET) {
        settlementWatcher?.disconnect();
      }
    }
    return {
      ok,
      spooled: queued,
      wordCount: article.wordCount,
      extractor: article.extractor,
      format: article.format,
    };
  } catch {
    return { ok: false, reason: 'runtime_send_failed' };
  } finally {
    if (preview && captureSession === sessionKey && previewState === 'pending') previewState = 'attempted';
    if (!preview && inFlightSession === captureSession) {
      inFlightSession = null;
    }
  }
}

// ---------------- Shadow-DOM Promnesia Contextual Sidebar ----------------
function removeSidebar(): void {
  document.getElementById(SIDEBAR_HOST_ID)?.remove();
}

function sourceLabel(src?: string): string {
  const map: Record<string, string> = {
    ai_chat: 'AI 对话',
    clipboard: '剪贴板',
    voice: '录音',
    browser: '浏览器',
    window: '窗口',
    vault: 'Vault',
    notes: '笔记',
    calendar: '日程',
  };
  if (src && map[src]) return map[src];
  if (src?.startsWith('im.')) return '聊天消息';
  if (src?.startsWith('notes.')) return '笔记';
  return src || 'context';
}

export function mountSidebar(items: RelatedItem[], hubUrl: string): void {
  removeSidebar();
  if (!items.length) return;

  const host = document.createElement('div');
  host.id = SIDEBAR_HOST_ID;
  host.style.position = 'fixed';
  host.style.right = '16px';
  host.style.bottom = '16px';
  host.style.zIndex = '2147483640';
  document.documentElement.appendChild(host);

  const shadow = host.attachShadow({ mode: 'open' });
  const base = isLocalHubUrl(hubUrl) ? hubUrl.trim().replace(/\/$/, '') : DEFAULT_SETTINGS.hubUrl;
  const style = document.createElement('style');
  style.textContent = `
    .wrap { display: flex; flex-direction: column; align-items: flex-end; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }
    .pill {
      background: #141413;
      color: #faf9f6;
      border: 1px solid rgba(255,255,255,0.16);
      border-radius: 999px;
      padding: 7px 13px;
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
      box-shadow: 0 6px 20px rgba(0,0,0,0.22);
      display: inline-flex;
      align-items: center;
      gap: 6px;
    }
    .dot { width: 7px; height: 7px; border-radius: 50%; background: #22c55e; display: inline-block; }
    .drawer {
      margin-bottom: 8px;
      width: 340px;
      max-height: 430px;
      overflow-y: auto;
      background: #ffffff;
      color: #18181b;
      border: 1px solid #e4e4e7;
      border-radius: 12px;
      padding: 12px 14px;
      box-shadow: 0 14px 36px rgba(0,0,0,0.16);
      display: none;
    }
    .drawer.open { display: block; }
    .hdr { display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; }
    .hdr strong { font-size: 13px; }
    .hdr-actions { display: flex; gap: 10px; align-items: center; }
    .close { background: none; border: none; color: #71717a; cursor: pointer; font-size: 14px; padding: 0 2px; }
    .card { border-top: 1px solid #f0f0f2; padding: 8px 0; font-size: 12px; }
    .meta { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
    .badge { display: inline-block; background: #eff6ff; color: #1d4ed8; border-radius: 4px; padding: 1px 6px; font-size: 10px; font-weight: 600; }
    .proj { display: inline-block; background: #f4f4f5; color: #52525b; border-radius: 4px; padding: 1px 6px; font-size: 10px; }
    a { color: #18181b; text-decoration: none; font-weight: 600; }
    a:hover { color: #2563eb; text-decoration: underline; }
    .snip { color: #52525b; margin-top: 4px; line-height: 1.45; }
  `;

  const wrap = document.createElement('div');
  wrap.className = 'wrap';

  const drawer = document.createElement('div');
  drawer.className = 'drawer';
  const hdr = document.createElement('div');
  hdr.className = 'hdr';
  const hTitle = document.createElement('strong');
  hTitle.textContent = 'Raw Memory · 跨渠道关联';
  const hdrActions = document.createElement('div');
  hdrActions.className = 'hdr-actions';
  const wbLink = document.createElement('a');
  wbLink.href = base;
  wbLink.target = '_blank';
  wbLink.rel = 'noopener noreferrer';
  wbLink.textContent = '工作台 ↗';
  wbLink.style.fontSize = '11px';
  wbLink.style.color = '#2563eb';
  const closeBtn = document.createElement('button');
  closeBtn.className = 'close';
  closeBtn.textContent = '×';
  closeBtn.title = '隐藏侧边栏';
  closeBtn.addEventListener('click', () => removeSidebar());
  hdrActions.append(wbLink, closeBtn);
  hdr.append(hTitle, hdrActions);
  drawer.appendChild(hdr);

  for (const item of items.slice(0, 8)) {
    const card = document.createElement('div');
    card.className = 'card';
    const meta = document.createElement('div');
    meta.className = 'meta';
    const badge = document.createElement('span');
    badge.className = 'badge';
    badge.textContent = sourceLabel(item.source || item.kind);
    meta.appendChild(badge);
    if (item.project) {
      const proj = document.createElement('span');
      proj.className = 'proj';
      proj.textContent = item.project;
      meta.appendChild(proj);
    }
    const link = document.createElement('a');
    link.href = item.episode_id
      ? `${base}/#/episodes/${encodeURIComponent(item.episode_id)}`
      : base;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    link.textContent = (item.title || item.id).slice(0, 72);
    meta.appendChild(link);
    card.appendChild(meta);
    if (item.snippet) {
      const snip = document.createElement('div');
      snip.className = 'snip';
      snip.textContent = item.snippet.slice(0, 140);
      card.appendChild(snip);
    }
    drawer.appendChild(card);
  }

  const pill = document.createElement('button');
  pill.className = 'pill';
  const dot = document.createElement('span');
  dot.className = 'dot';
  const label = document.createElement('span');
  label.textContent = `Raw Memory · ${items.length} 条关联`;
  pill.append(dot, label);
  pill.addEventListener('click', () => drawer.classList.toggle('open'));

  wrap.append(drawer, pill);
  shadow.append(style, wrap);
}

async function refreshSidebarForCurrentUrl(): Promise<void> {
  relatedItems = [];
  if (__READER_STORE__ || !settings?.sidebarEnabled || !permitted() || feedSite(currentUrl)) {
    removeSidebar();
    return;
  }
  const sidebarVisit = sessionKey;
  const rel = await pageRequest({ type: 'GET_RELATED', url: currentUrl })
    .catch(() => null);
  if (sidebarVisit !== sessionKey || !isSameDocumentAnchorOnlyChange(currentUrl, location.href)) return;
  if (rel?.items?.length) {
    relatedItems = rel.items as RelatedItem[];
    mountSidebar(relatedItems, settings.hubUrl);
  } else {
    removeSidebar();
  }
}

function reportActiveTabPresence(opts?: { isUserCopy?: boolean }): void {
  if (incognito || !settings || !settings.enabled) return;
  if (document.visibilityState !== 'visible' || !lastWindowFocused) return;
  const targetUrl = window.location.href;
  if (!targetUrl || isDomainBlocked(targetUrl, settings.blockedDomains)) return;
  if (!__READER_STORE__) void pageRequest({
      type: 'REPORT_ACTIVE_TAB',
      isUserCopy: Boolean(opts?.isUserCopy),
    })
    .catch(() => {});
}

function handleRouteChange(nextUrl: string, flushCurrent = true, reset = false): void {
  if (!nextUrl) return;
  if (!reset && isSameDocumentAnchorOnlyChange(currentUrl, nextUrl)) {
    // Fragment-only navigation can still switch from a feed into a private panel.
    if (nextUrl === currentUrl || (permitted() === permitted(settings, nextUrl) &&
        (!settings?.trackObjects || eligibleObjectUrl(currentUrl) === eligibleObjectUrl(nextUrl)))) return;
  }
  settlementWatcher?.clearTimers();
  if (selectionTimer !== null) {
    window.clearTimeout(selectionTimer);
    selectionTimer = null;
  }
  if (
    flushCurrent &&
    window.location.href === currentUrl &&
    (!captured || capturedCharCount < SPA_SETTLEMENT_CHAR_TARGET)
  ) {
    void emitPageEvent({ force: false, allowUpgrade: captured, syncOnly: true });
  }
  pause('route', Date.now(), reset && !permitted());
  noteMenu = undefined;
  currentUrl = nextUrl;
  sessionKey = newVisitId();
  captureSeq = highestQuarter = lastForeground = operationCount = 0;
  pageSeq = deliveredThrough = 0;
  progress = new ReadingProgress();
  estimateAttempted = false;
  failedExtractions = 0;
  lastScrollable = false;
  lastSource = undefined;
  wasTruncated = pageSpooled = false;
  previewState = 'ready';
  captured = false;
  capturedCharCount = 0;
  capturedHash = '';
  capturedExtractor = undefined;
  upgradeAttempts = 0;
  lastExtractor = undefined;
  lastFormat = undefined;
  lastWordCount = undefined;
  lastSkipReason = undefined;
  excerpts = [];
  selectionCount = 0;
  copyCount = 0;
  lastSelectionText = '';
  revokedClipEpochs.clear();
  removeClipToast();
  dismissNoteFeedback();
  tracker = new EffectiveDwellTracker({
    pageVisible: document.visibilityState === 'visible',
    windowFocused: lastWindowFocused,
    userActive: lastUserActive,
  });
  removeSidebar();
  if (!permitted()) tracker.update({ windowFocused: false });
  else {
    void pageRequest({ type: 'BEGIN_VISIT', visit: sessionKey, page: pageRef(currentUrl) }).catch(() => {});
    resume();
  }
  void refreshSidebarForCurrentUrl();
  reportActiveTabPresence();
}

function resolveNextHistoryUrl(urlArg: string | URL | null | undefined): string {
  if (!urlArg) return window.location.href;
  try {
    return new URL(String(urlArg), window.location.href).href;
  } catch {
    return window.location.href;
  }
}

function installSpaHooks(): void {
  const origPush = history.pushState.bind(history);
  const origReplace = history.replaceState.bind(history);
  history.pushState = (...args: Parameters<History['pushState']>) => {
    const nextHref = resolveNextHistoryUrl(args[2]);
    // Capture outgoing SPA page BEFORE mutating URL / DOM state
    if (
      !isSameDocumentAnchorOnlyChange(currentUrl, nextHref) &&
      (!captured || capturedCharCount < SPA_SETTLEMENT_CHAR_TARGET)
    ) {
      void emitPageEvent({ force: false, allowUpgrade: captured, syncOnly: true });
    }
    origPush(...args);
    handleRouteChange(window.location.href, false);
  };
  history.replaceState = (...args: Parameters<History['replaceState']>) => {
    const nextHref = resolveNextHistoryUrl(args[2]);
    if (
      !isSameDocumentAnchorOnlyChange(currentUrl, nextHref) &&
      (!captured || capturedCharCount < SPA_SETTLEMENT_CHAR_TARGET)
    ) {
      void emitPageEvent({ force: false, allowUpgrade: captured, syncOnly: true });
    }
    origReplace(...args);
    handleRouteChange(window.location.href, false);
  };
  // On popstate/hashchange/Navigation API, window.location & DOM have already transitioned to the new route
  window.addEventListener('popstate', () => handleRouteChange(window.location.href, false));
  window.addEventListener('hashchange', () => handleRouteChange(window.location.href, false));
  const navApi = (window as unknown as {
    navigation?: { addEventListener?: (type: string, listener: () => void) => void };
  }).navigation;
  if (navApi && typeof navApi.addEventListener === 'function') {
    navApi.addEventListener('currententrychange', () => handleRouteChange(window.location.href, false));
  }
}

function installHydrationObserver(): void {
  if (typeof MutationObserver === 'undefined' || !document.body) return;
  settlementWatcher?.disconnect();
  settlementWatcher = new SpaSettlementWatcher({
    debounceMs: SPA_DEBOUNCE_MS,
    maxWaitMs: SPA_MAX_WAIT_MS,
    shouldSchedule: () =>
      Boolean(settings && settings.enabled && !incognito && tracker.getDwellMs() >= settings.minDwellMs),
    isComplete: () =>
      Boolean(
        (captured && capturedCharCount >= SPA_SETTLEMENT_CHAR_TARGET) ||
        (!captured && failedExtractions >= 3) || upgradeAttempts >= MAX_UPGRADE_ATTEMPTS,
      ),
    onUrlChanged: (nextUrl) => handleRouteChange(nextUrl, false),
    onSettle: () => {
      if (!canObserve()) return;
      if (!captured && failedExtractions < 3 && inFlightSession !== sessionKey) {
        failedExtractions++;
        void emitPageEvent({ force: false });
      } else if (captured && capturedCharCount < SPA_SETTLEMENT_CHAR_TARGET && upgradeAttempts < MAX_UPGRADE_ATTEMPTS) {
        void emitPageEvent({ force: false, allowUpgrade: true });
      }
    },
  });
  settlementWatcher.observe(document.body);
}

async function fetchConfigWithRetry(): Promise<{
  settings?: ExtensionSettings;
  incognito?: boolean;
  windowFocused?: boolean;
  userActive?: boolean;
} | null> {
  const delays = [0, 1000, 2500, 5000];
  for (const ms of delays) {
    if (ms > 0) {
      await new Promise((resolve) => window.setTimeout(resolve, ms));
    }
    const cfg = await pageRequest({
      type: 'GET_CONFIG', visit: sessionKey, page: pageRef(currentUrl),
    }).catch(() => null);
    if (cfg?.settings) {
      return cfg;
    }
  }
  return null;
}

async function init(): Promise<void> {
  const cfg = await fetchConfigWithRetry();
  if (!cfg?.settings) return;
  incognito = Boolean(cfg.incognito);
  if (incognito) return;

  settings = cfg.settings as ExtensionSettings;
  lastWindowFocused = Boolean(cfg.windowFocused);
  lastUserActive = Boolean(cfg.userActive);
  // Keep route and signal listeners installed on paused/blocked SPA routes,
  // but never start an extraction or a timer for them.
  const allowed = permitted();
  tracker = new EffectiveDwellTracker({
    pageVisible: document.visibilityState === 'visible',
    windowFocused: lastWindowFocused,
    userActive: lastUserActive,
  });

  if (!allowed) tracker.update({ pageVisible: false });
  installSpaHooks();
  document.addEventListener('contextmenu', (event) => {
    if (!event.isTrusted) return;
    noteMenu = undefined;
    const target = event.composedPath()[0];
    if (target instanceof Element && permitted() && permitted(settings, location.href)
        && isSameDocumentAnchorOnlyChange(currentUrl, location.href)) {
      noteMenu = { anchor: noteAnchor(target, sessionKey), point: { x: event.clientX, y: event.clientY } };
    }
  }, true);
  // Some SPAs replace their bootstrap URL before the worker returns settings.
  if (!isSameDocumentAnchorOnlyChange(currentUrl, location.href)) handleRouteChange(location.href, false);
  else resume();

  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState !== 'visible') {
      pendingNavigation.flush();
      activity('foreground');
      pause('hidden');
    }
    if (document.visibilityState !== 'visible') tracker.update({ pageVisible: false });
    if (document.visibilityState === 'visible') {
      void synchronizeSignals();
      reportActiveTabPresence();
    } else if (!captured || capturedCharCount < SPA_SETTLEMENT_CHAR_TARGET) {
      void emitPageEvent({ force: false, allowUpgrade: captured });
    }
  });

  window.addEventListener('scroll', updateScrollDepth, { passive: true });
  document.addEventListener('click', observeLinkOrReaction, true);
  document.addEventListener('auxclick', observeLinkOrReaction, true);

  document.addEventListener('selectionchange', (event) => {
    if (selectionTimer !== null) window.clearTimeout(selectionTimer);
    if (!event.isTrusted || !canObserve()) return;
    if (!window.getSelection()?.toString().trim()) {
      lastSelectionText = '';
      return;
    }
    const selectedOn = sessionKey;
    selectionTimer = window.setTimeout(() => {
      if (selectedOn !== sessionKey || !canObserve() || isExcludedSelection(window.getSelection())) return;
      const sel = window.getSelection()?.toString().trim() || '';
      if (sel && sel !== lastSelectionText && !containsInlineSecret(sel)) {
        lastSelectionText = sel;
        captureExcerpt(sel, 'selection');
      }
    }, 1200);
  });

  document.addEventListener('copy', (event) => {
    if (!event.isTrusted || !canObserve() || isExcludedSelection(window.getSelection())
      || isExcludedContentNode(document.activeElement)) return;
    reportActiveTabPresence({ isUserCopy: true });
    const sel = window.getSelection()?.toString().trim() || '';
    if (sel && !containsInlineSecret(sel)) {
      captureExcerpt(sel, 'copy');
    }
  });

  document.addEventListener('click', (event) => {
    if (!settings?.recordActivity || !event.isTrusted || !canObserve()) return;
    const node = event.composedPath()[0];
    if (!(node instanceof Element) || isExcludedInteractionNode(node)) return;
    const kind = controlKind(node);
    if (kind) activity(kind);
  }, true);
  document.addEventListener('submit', (event) => {
    if (!settings?.recordActivity || !event.isTrusted || !canObserve()) return;
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || isExcludedContentNode(form.parentElement)
        || form.querySelector('input[type=password],input[autocomplete^="cc-"],input[autocomplete=one-time-code]')) return;
    // This is an event, not proof that a submission succeeded.
    activity('submit');
  }, true);

  window.addEventListener('pagehide', () => {
    pendingNavigation.flush();
    noteMenu = undefined;
    clipRequest++;
    removeClipToast();
    dismissNoteFeedback();
    activity('foreground');
    pause('pagehide');
    tracker.update({ pageVisible: false });
    if (!captured || capturedCharCount < SPA_SETTLEMENT_CHAR_TARGET) {
      void emitPageEvent({ force: false, allowUpgrade: captured, syncOnly: true });
    }
  });

  window.addEventListener('pageshow', () => { void synchronizeSignals(); });

  void refreshSidebarForCurrentUrl();
  if (document.visibilityState === 'visible') {
    reportActiveTabPresence();
  }
}

let signalGeneration = 0;
function applySignals(focused: boolean, active: boolean): void {
  const wasActive = tracker.isAllActive();
  const visible = document.visibilityState === 'visible';
  if (wasActive && (!focused || !active || !permitted() || !visible)) {
    activity('foreground');
    pause(!active ? 'idle' : visible ? 'blur' : 'hidden');
  }
  lastWindowFocused = focused;
  lastUserActive = active;
  tracker.update({ windowFocused: focused && permitted(), userActive: active, pageVisible: visible });
  if (!wasActive && tracker.isAllActive()) resume();
}
async function synchronizeSignals(): Promise<void> {
  const generation = ++signalGeneration;
  // A duplicate pageshow or settings refresh must not split an active interval.
  const cfg = await pageRequest({ type: 'GET_CONFIG' }).catch(() => null);
  if (generation !== signalGeneration) return;
  if (!cfg?.settings || cfg.incognito) {
    if (__READER_STORE__ && cfg?.reason === 'disabled' && settings?.enabled) {
      settings = { ...settings, enabled: false };
      handleRouteChange(location.href, false, true);
    }
    applySignals(false, false);
    return;
  }
  settings = cfg.settings;
  applySignals(cfg.windowFocused === true, cfg.userActive === true);
}

if (typeof chrome !== 'undefined' && chrome.storage?.onChanged) {
  chrome.storage.onChanged.addListener((changes, area) => {
    if (area !== 'local' || !changes.context_hub_settings_v1 || incognito) return;
    if (!settings) return;
    const raw = changes.context_hub_settings_v1.newValue ?? null;
    const parsed = __READER_STORE__ ? readerSettings(raw, true) : parseSettings(raw);
    const next = parsed && (!__READER_STORE__ || parsed.readerSession === readerTab.session)
      ? (__READER_STORE__ ? parsed : { ...parsed, ownerToken: '', vaultExtensionToken: '' })
      : { ...settings, enabled: false };
    const changed = permitted(settings) !== permitted(next) || settings.browserLabel !== next.browserLabel
      || settings.trackReading !== next.trackReading || settings.trackFeed !== next.trackFeed
      || settings.trackObjects !== next.trackObjects;
    settings = next;
    if (changed) handleRouteChange(location.href, false, true);
    else if (!next.sidebarEnabled) removeSidebar();
    void synchronizeSignals();
  });
}

if (typeof chrome !== 'undefined' && chrome.runtime?.onMessage) {
  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (!__READER_STORE__) {
      if (msg?.type === 'AI_HISTORY_READ') return false; // Dedicated async listener.
      if (aiSite(location.href) && msg?.type !== 'APPLY_BLIND_FILL') {
        // Never downgrade an AI conversation to a generic Note or excerpt.
        if ((msg?.type === 'MARK_NOTE' || msg?.type === 'CLIP_SELECTION') &&
            msg.pageUrl === location.href && !chrome.extension?.inIncognitoContext) {
          beginNoteFeedback().fail('此页仅支持通过「AI 对话」保存');
        }
        sendResponse(msg?.type === 'GET_PAGE_STATUS'
          ? { url: location.href, aiStatus: aiStatus?.() }
          : { ok: false, reason: 'ai_conversation' });
        return true;
      }
    }
    if (msg?.type === 'CLIP_REVOKED') {
      const ok = recordClipUndo(msg.sourceId);
      if (ok && msg.sourceId === visibleClip) removeClipToast();
      sendResponse({ ok });
      return true;
    }
    if (msg?.type === 'PAGE_DELIVERED' && msg.visit === sessionKey && Number.isSafeInteger(msg.seq)) {
      deliveredThrough = Math.max(deliveredThrough, msg.seq);
      if (pageSeq <= deliveredThrough) pageSpooled = false;
      sendResponse({ ok: true });
      return true;
    }
    if (msg?.type === 'SIGNAL_STATE') {
      signalGeneration++;
      applySignals(msg.windowFocused === true, msg.userActive === true);
      sendResponse({ dwellMs: tracker.getDwellMs() });
      return true;
    }
    if (msg?.type === 'SPA_URL_CHANGED' && typeof msg.url === 'string') {
      handleRouteChange(window.location.href, false);
      sendResponse({ ok: true });
      return true;
    }
    if (msg?.type === 'GET_PAGE_STATUS') {
      const selection = window.getSelection();
      const blocked = !permitted();
      const site = feedSite(currentUrl);
      const selPreview = blocked || (site && !isFeedSelection(selection, site))
        || isExcludedSelection(selection) || isExcludedContentNode(document.activeElement)
        ? '' : redactInlineSecrets((selection?.toString() || '').replace(/\s+/g, ' ').trim());
      const status: PageLiveStatus = {
        url: currentUrl,
        domain: extractDomain(currentUrl),
        dwellMs: Math.round(tracker.getDwellMs()),
        scrollDepth: tracker.getScrollDepth(),
        captured: captured || previewState === 'saved',
        captureStage: previewState === 'saved' ? 'preview' : undefined,
        excerptCount: excerpts.length,
        blocked,
        operationCount, copyCount, scrollable: scrollPosition() !== null,
        contentSource: lastSource, truncated: wasTruncated, spooled: pageSpooled,
        relatedCount: relatedItems.length,
        hasSelection: selPreview.length > 0,
        selectionPreview: selPreview.slice(0, 120),
        lastExtractor,
        lastFormat,
        lastWordCount,
        lastSkipReason,
      };
      sendResponse(status);
      return true;
    }
    if (msg?.type === 'MARK_NOTE') {
      void markNote(msg.pageUrl, msg.selectionText).then(sendResponse).catch(() => sendResponse({ ok: false }));
      return true;
    }
    if (msg?.type === 'CLIP_SELECTION') {
      if (msg.pageUrl && !isSameDocumentAnchorOnlyChange(msg.pageUrl, location.href)) {
        sendResponse({ ok: false, reason: 'url_mismatch' });
        return true;
      }
      void clipActiveSelection(
        typeof msg.selectionText === 'string' ? msg.selectionText : undefined,
        typeof msg.note === 'string' ? msg.note : undefined,
      ).then((res) => sendResponse(res));
      return true;
    }
    if (msg?.type === 'CAPTURE_NOW') {
      if (msg.pageUrl && !isSameDocumentAnchorOnlyChange(msg.pageUrl, location.href)) {
        sendResponse({ ok: false, reason: 'url_mismatch' });
        return true;
      }
      void emitPageEvent({
        force: true,
        pinned: true,
        note: typeof msg.note === 'string' ? msg.note : undefined,
      }).then((res) => sendResponse(res));
      return true;
    }
    if (!__READER_STORE__ && msg?.type === 'APPLY_BLIND_FILL') {
      // Navigation can also finish after the worker's last tab check.
      const boundOrigin = typeof msg.boundOrigin === 'string'
        ? msg.boundOrigin
        : (typeof msg.expectedOrigin === 'string' ? msg.expectedOrigin : '');
      const expectedOrigin = typeof msg.expectedOrigin === 'string' ? msg.expectedOrigin : boundOrigin;
      if (window.top !== window || _sender.id !== chrome.runtime.id ||
          document.hidden || !boundOrigin || boundOrigin !== location.origin || expectedOrigin !== location.origin) {
        sendResponse(null);
        return true;
      }
      const fields = (msg.fields && typeof msg.fields === 'object') ? (msg.fields as Record<string, unknown>) : {};
      const selMap = (msg.selectorMap && typeof msg.selectorMap === 'object') ? (msg.selectorMap as Record<string, string>) : {};
      const res = fillFieldsInDocument(document, fields, selMap);
      sendResponse(res);
      return true;
    }
    return false;
  });
}

if (typeof chrome !== 'undefined' && typeof chrome.runtime?.sendMessage === 'function') {
  if (!__READER_STORE__ && aiSite(location.href)) {
    bindHistoryReader();
    aiStatus = monitorAiPage();
  } else void init();
}
