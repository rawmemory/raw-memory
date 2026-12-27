import type { BrowserRawEvent, ClipPrivacySetting } from './types';

type Privacy = NonNullable<BrowserRawEvent['privacy']>;

// Only a fresh desktop capture may opt into device-scoped Agent use. The
// separately consented store edition keeps its existing observation policy.
export function observationPrivacy(): Privacy {
  return __READER_STORE__ ? { tier: 'local_only' } : { tier: 'shareable', device_bound: true, locked: true };
}

export function hasObservationScope(privacy: BrowserRawEvent['privacy']): boolean {
  return privacy?.tier === 'local_only' || (!__READER_STORE__ &&
    privacy?.tier === 'shareable' && privacy.device_bound === true && privacy.locked === true);
}

export function excerptPrivacy(tier: ClipPrivacySetting | undefined, feed: boolean): Privacy | undefined {
  if (tier === 'local_only') return { tier };
  if (feed) return observationPrivacy();
  return tier === 'shareable' ? { tier } : undefined;
}

// Revisions of the same queued observation keep the original restriction.
// This applies both to spool replacement and a newer direct delivery.
export function keepPriorRestriction(event: BrowserRawEvent, prior: BrowserRawEvent['privacy']): BrowserRawEvent {
  if (!__READER_STORE__ && prior?.tier === 'local_only' && event.privacy?.tier !== 'redacted') {
    return { ...event, privacy: { ...prior } };
  }
  return event;
}
