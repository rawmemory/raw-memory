/** A document, a sanitized route and a single visit are different identities.
 * No URLs, profile names or DOM strings in the primary key. */
import { observationPrivacy } from './observation_privacy';
import { canonicalizeUrl, stableShortHash } from './sanitizer';
import type { BrowserRawEvent, PageAction } from './types';

export function newVisitId(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
}

export function pageRef(raw: string): string {
  const url = new URL(raw);
  const route = /^#!?\//.test(url.hash) ? url.hash.slice(1).replace(/^!/, '') : '';
  // Ordinary #headings share a page. A hash router has its own path/query.
  // Use a fixed origin to ensure an odd route cannot become a network target.
  const normalizedRoute = route ? canonicalizeUrl('https://route.invalid' + route) : '';
  return stableShortHash(JSON.stringify([url.protocol, url.host, canonicalizeUrl(raw), normalizedRoute]));
}

export function captureContext(url: string, visit: string, seq: number) {
  return {
    capture_method: 'mv3' as const, engine: 'chromium' as const, visit_id: visit,
    page_ref: pageRef(url), capture_seq: seq, duration_source: 'foreground' as const,
  };
}

export function scrollProgress(viewport: number, height: number, y: number): number | null {
  const range = height - viewport;
  if (![viewport, height, y].every(Number.isFinite) || viewport <= 0 || range <= 0) return null;
  return Math.min(1, Math.max(0, y / range));
}

export function controlKind(target: Element): PageAction | null {
  // Never collect labels, target URLs, selectors, form fields or input values.
  const control = target.closest('a[href],button,summary,[role="link"],[role="button"],[role="tab"]');
  if (!control || control.matches(':disabled,[aria-disabled="true"]')) return null;
  if (control.matches('a[href],[role="link"]')) return 'link_click';
  if (control.matches('button,[role="button"]')) return 'button_click';
  return 'control_click';
}

export function buildActivity(params: {
  visit: string; seq: number; url: string; at: number; action: PageAction;
  dwell: number; depth: number; scrollable: boolean;
}): BrowserRawEvent {
  const norm = canonicalizeUrl(params.url).split('?')[0];
  const parent = 'mv3:' + params.visit;
  return {
    source: 'browser', kind: 'page_activity', t_start: params.at, t_end: params.at, actor: 'self',
    content: { title: '', url: norm, url_norm: norm, text: '' },
    context: {
      ...captureContext(params.url, params.visit, params.seq), action: params.action,
      action_source: params.action === 'scroll' ? 'viewport'
        : params.action === 'foreground' ? 'focus_gate' : 'trusted_event',
      dwell_ms: Math.round(params.dwell), scroll_depth: params.depth, scrollable: params.scrollable,
      parent_source_id: parent, word_count: 0, curation_tier: 'raw', content_source: 'none',
    },
    provenance: { connector: 'browser-mv3', source_id: parent + '#act-' + params.seq, locator: norm },
    privacy: observationPrivacy(),
  };
}

/** Opaque references for the same tab/window during one browser run.
 * An install ref identifies an extension installation, not a person. */
export const BROWSER_LABELS = [
  'ego-lite', 'chrome', 'arc', 'edge', 'brave', 'dia', 'comet', 'vivaldi', 'opera', 'chromium',
];
const cache = new Map<string, Promise<string>>();
function localId(area: 'local' | 'session', key: string): Promise<string> {
  const pending = cache.get(key);
  if (pending) return pending;
  const value = (async () => {
    const found = (await chrome.storage[area].get(key))[key];
    if (typeof found === 'string' && /^[0-9a-f]{32}$/.test(found)) return found;
    if (found !== undefined) throw new Error('Invalid browser reference');
    const generated = newVisitId();
    await chrome.storage[area].set({ [key]: generated });
    return generated;
  })();
  cache.set(key, value);
  return value;
}

export async function attributeTab(event: BrowserRawEvent, tab: chrome.tabs.Tab, documentId?: string, browserLabel?: string) {
  const [profile, run] = await Promise.all([
    localId('local', 'rm_browser_install_v1').catch(() => ''),
    localId('session', 'rm_browser_run_v1').catch(() => ''),
  ]);
  if (profile) event.context.profile_ref = stableShortHash(profile);
  if (run) {
    if (typeof tab.id === 'number') event.context.tab_ref = stableShortHash(run + '/tab/' + tab.id);
    if (typeof tab.windowId === 'number') event.context.window_ref = stableShortHash(run + '/window/' + tab.windowId);
    if (documentId) event.context.document_ref = stableShortHash(run + '/doc/' + documentId);
  }
  // Several Chromium forks advertise "Google Chrome", even in UA-CH. Never
  // use that compatibility value as a browser identity.
  delete event.context.browser;
  delete event.context.browser_source;
  if (browserLabel && BROWSER_LABELS.includes(browserLabel)) {
    event.context.browser = browserLabel;
    event.context.browser_source = 'user_label';
  }
}
