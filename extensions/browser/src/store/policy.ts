import { DEFAULT_SETTINGS, parseSettings, type BrowserRawEvent, type ExtensionSettings } from '../types';

export const WEB_ORIGINS = ['http://*/*', 'https://*/*'];
export const READER_ID = 'reading-v1';

// Fixed for the lifetime of one injected document. A tab left open across
// opt-out and re-approval must reload before it can produce new evidence.
export const readerTab: { session?: string } = {};

export function activeReader(settings: ExtensionSettings, popup: boolean, session?: unknown) {
  return settings.enabled && !!settings.readerSession && (popup || session === settings.readerSession);
}

// No local-edition settings, missing fields, old disclosures or host grants can opt in.
export function damaged(raw: unknown): boolean {
  if (raw === undefined) return false;
  const config = raw as { blockedDomains?: unknown; readerRepair?: unknown };
  return !parseSettings(raw) || !Array.isArray(config.blockedDomains) || config.readerRepair === true;
}

export function readerSettings(raw: unknown, hasAccess: boolean): ExtensionSettings {
  const parsed = parseSettings(raw);
  const config = raw as Partial<ExtensionSettings> | undefined;
  const enabled = hasAccess && !damaged(raw) && !!parsed && config?.enabled === true &&
    config.readerDisclosure === 1 && typeof config.readerSession === 'string' &&
    /^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/.test(config.readerSession) && typeof config.trackFeed === 'boolean' &&
    typeof config.trackLinks === 'boolean' && typeof config.readerShare === 'boolean' &&
    Array.isArray(config.blockedDomains);
  return {
    ...DEFAULT_SETTINGS,
    enabled,
    ...(enabled && { readerSession: config.readerSession, readerDisclosure: 1 }),
    blockedDomains: parsed?.blockedDomains ?? [],
    trackFeed: enabled && config.trackFeed === true,
    trackLinks: enabled && config.trackLinks === true,
    readerShare: enabled && config.readerShare === true,
    clipPrivacyTier: enabled && config.readerShare === true ? 'auto' : 'local_only',
  };
}

export function readerVisibility(event: BrowserRawEvent, settings: ExtensionSettings) {
  if (settings.readerShare !== true && event.privacy?.tier !== 'redacted') {
    event.privacy = { ...event.privacy, tier: 'local_only' };
  }
}

export function readerPopup(sender: chrome.runtime.MessageSender): boolean {
  return sender.id === chrome.runtime.id && sender.url === chrome.runtime.getURL('popup.html') &&
    !sender.tab?.incognito && !sender.frameId;
}
