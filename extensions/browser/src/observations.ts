import { aiSite } from './ai_routes';
import { attributeTab, pageRef } from './page_evidence';
import { canonicalizeUrl, isDomainBlocked, stableShortHash } from './sanitizer';
import { feedAllowed, feedSite } from './feed_recipe';
import { eligibleObjectUrl } from './object_policy';
import { NavigationLeads } from './navigation';
import { hasObservationScope } from './observation_privacy';
import { DEFAULT_SETTINGS, type BrowserRawEvent, type ExtensionSettings } from './types';

const leads = new NavigationLeads();
const visitId = /^[\da-f]{32}$/;
const digest = /^[\da-f]{16}$/;
const registrationKey = (id: number) => 'rm_active_visit_' + id;

export function admissible(rawUrl: string, settings: ExtensionSettings) {
  if (!settings.enabled || aiSite(rawUrl) || isDomainBlocked(rawUrl, settings.blockedDomains)) return false;
  const site = feedSite(rawUrl);
  return !site || (settings.trackFeed !== false && feedAllowed(rawUrl, site));
}

export function mayDeliver(ev: BrowserRawEvent, settings: ExtensionSettings) {
  if (!admissible(ev.content.url, settings)) return false;
  // Never allow a whole-page fallback or an unscoped legacy excerpt on a feed.
  const site = feedSite(ev.content.url);
  const page = ev.kind === 'page_read' || ev.kind === 'page_pin';
  if (site && page) return false;
  if (!page && (site || ev.kind !== 'excerpt') && !hasObservationScope(ev.privacy)) return false;
  switch (ev.kind) {
    case 'page_read':
      // Re-check the short-read policy on immediate delivery and offline retries.
      return ev.context.capture_stage !== 'preview' ||
        (settings.trackReading !== false && settings.minDwellMs === DEFAULT_SETTINGS.minDwellMs
          && eligibleObjectUrl(ev.content.url));
    case 'content_note': {
      const item = ev.context.item_url;
      if (ev.context.action !== 'note' ||
          ev.context.action_source !== 'extension_command') return false;
      if (!site) return !item && ev.context.note_target !== 'post';
      return !!item && ev.context.note_target !== 'page' && feedAllowed(item, site)
        && !isDomainBlocked(item, settings.blockedDomains);
    }
    case 'reading_progress': return settings.trackReading !== false;
    case 'link_follow': return settings.trackLinks !== false &&
      !!ev.content.source_url && admissible(ev.content.source_url, settings);
    case 'object_view':
    case 'object_action':
    case 'media_progress':
      return settings.trackObjects === true && !feedSite(ev.content.url) && eligibleObjectUrl(ev.content.url)
        && (!ev.context.item_url || (eligibleObjectUrl(ev.context.item_url)
          && !isDomainBlocked(ev.context.item_url, settings.blockedDomains)));
    case 'feed_view':
    case 'feed_reaction': return settings.trackFeed !== false && !!feedSite(ev.content.url);
    case 'page_activity': return settings.recordActivity === true;
    default: return true;
  }
}

export function forgetTab(tabId: number) {
  leads.clear(tabId);
  void chrome.storage.session?.remove(registrationKey(tabId)).catch(() => {});
}

export function invalidateLeads() { leads.clear(); }

function topPage(sender: chrome.runtime.MessageSender, settings: ExtensionSettings) {
  const tab = sender.tab;
  if (!tab || tab.id === undefined || tab.incognito || sender.frameId !== 0 ||
      !sender.url || !sender.documentId || !tab.url || !admissible(tab.url, settings)) return;
  if (sender.documentLifecycle && sender.documentLifecycle !== 'active') return;
  if (new URL(sender.url).origin !== new URL(tab.url).origin) return;
  return { tab: tab.id, page: pageRef(tab.url), url: canonicalizeUrl(tab.url).split('?')[0] };
}

// One session-storage binding per tab, no titles, browsing text, or URLs.
// Closing pagehide/SPA messages can arrive after tab.url has already changed.
interface Binding { document: string; visit: string; page: string; path: string }
const writes = new Map<number, Promise<void>>();

export async function registerDocument(
  visit: string, ref: string, sender: chrome.runtime.MessageSender, settings: ExtensionSettings,
) {
  if (!visitId.test(visit)) return;
  const current = topPage(sender, settings);
  if (!current || current.page !== ref) return;
  const key = registrationKey(current.tab);
  const binding: Binding = { document: sender.documentId!, visit, page: ref, path: stableShortHash(current.url) };
  const promise = (writes.get(current.tab) ?? Promise.resolve()).then(async () => {
    const before: Binding[] = (await chrome.storage.session.get(key))[key] || [];
    await chrome.storage.session.set({ [key]: [binding, ...before.filter(b => b.visit !== visit)].slice(0, 3) });
  }).catch(() => {});
  writes.set(current.tab, promise);
  const followed = settings.trackLinks !== false
    ? leads.take(sender.tab!, visit, sender.tab!.url!, settings.blockedDomains, Date.now()) : undefined;
  await promise;
  if (writes.get(current.tab) === promise) writes.delete(current.tab);
  if (followed && mayDeliver(followed, settings)) {
    await attributeTab(followed, sender.tab!, sender.documentId, settings.browserLabel);
    return followed;
  }
}

export function noteLink(
  msg: { visit: string; page: string; target: string; item?: string; viewSeq?: number; expanded?: string },
  sender: chrome.runtime.MessageSender, settings: ExtensionSettings,
) {
  if (settings.trackLinks === false || !visitId.test(msg.visit) ||
      !digest.test(msg.target) || (msg.expanded && !digest.test(msg.expanded))) return false;
  const current = topPage(sender, settings);
  if (!current || msg.page !== current.page || msg.page === msg.target) return false;
  if (msg.item && (!digest.test(msg.item) || (!feedSite(current.url) &&
      (settings.trackObjects !== true || !eligibleObjectUrl(sender.tab!.url!))))) return false;
  if (msg.viewSeq !== undefined && (!msg.item || !Number.isSafeInteger(msg.viewSeq) || msg.viewSeq < 1)) return false;
  leads.add({ ...current, viewSeq: msg.viewSeq, visit: msg.visit, target: msg.target, item: msg.item,
    expanded: msg.expanded, at: Date.now() });
  return true;
}

export async function validateObservations(
  events: BrowserRawEvent[], sender: chrome.runtime.MessageSender, settings: ExtensionSettings,
  matches: (ev: BrowserRawEvent, sender: chrome.runtime.MessageSender) => boolean,
): Promise<boolean> {
  // Chromium may renumber the outgoing main frame during a cross-origin swap.
  // A retiring frame must still match the *previously registered top document*
  // below. An unregistered subframe or a different document can never inherit it.
  const retiring = sender.documentLifecycle === 'pending_deletion' || sender.documentLifecycle === 'cached';
  if (!Array.isArray(events) || !events.length || events.length > 20 || (!retiring && sender.frameId !== 0) ||
      !sender.documentId || !sender.tab || sender.tab.id === undefined || sender.tab.incognito) return false;
  const id = sender.tab.id;
  let registered: Binding[] | undefined;
  for (const ev of events) {
    if (!['reading_progress', 'feed_view', 'feed_reaction', 'object_view', 'object_action', 'media_progress'].includes(ev.kind) ||
        ev.source !== 'browser' || ev.provenance.connector !== 'browser-mv3' ||
        ev.content.url !== ev.content.url_norm || ev.content.url !== ev.provenance.locator ||
        !mayDeliver(ev, settings)) return false;
    if (retiring || !matches(ev, sender)) {
      await writes.get(id);
      const key = registrationKey(id);
      registered ??= (await chrome.storage.session.get(key))[key] || [];
      if (!registered?.some(b => b.document === sender.documentId && b.page === ev.context.page_ref &&
          b.path === stableShortHash(ev.content.url) && b.visit === ev.context.visit_id)) return false;
    }
    await attributeTab(ev, sender.tab, sender.documentId, settings.browserLabel);
  }
  return true;
}
