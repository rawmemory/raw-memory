// Only inert, build-time profiles are supported. No remote code, custom JS,
// cookies, network requests, or arbitrary attribute extraction.
export type FeedAction = 'like' | 'save' | 'repost' | 'upvote';
// Exact SVG symbol IDs, bounded and disjoint across both states at build time.
type IconState = string | string[];
export interface FeedRecipe {
  schema: 1;
  name: string;
  hosts: string[];
  routes: string[];
  exclude: string[];
  root: string;
  card: string;
  text: string;
  author: string;
  permalink: string;
  controls: Partial<Record<FeedAction, [string, string]>>;
  link?: string;
  detailCard?: string;
  detailIdAttribute?: string;
  icons?: Partial<Record<FeedAction, [string, IconState, IconState]>>;
  semantic?: FeedAction[];
}

declare const __BROWSER_FEED_PROFILES__: FeedRecipe[];
export const feedProfiles = typeof __BROWSER_FEED_PROFILES__ !== 'undefined' ? __BROWSER_FEED_PROFILES__ : [];

export function matchesPath(path: string, pattern: string) {
  const pieces = path.replace(/\/$/, '').split('/');
  const tokens = pattern.replace(/\/$/, '').split('/');
  return pieces.length === tokens.length && tokens.every((t, i) => {
    if (t === ':hex24') return /^[a-f0-9]{24}$/i.test(pieces[i]);
    if (t === ':key') return /^[a-z0-9]{3,32}$/i.test(pieces[i]);
    if (t === ':slug') return /^[a-z0-9_-]{1,160}$/i.test(pieces[i]);
    if (t === ':id') return /^\d{1,32}$/.test(pieces[i]);
    if (t === ':user') return /^[a-z0-9_]{1,40}$/i.test(pieces[i]);
    return t === pieces[i];
  });
}

export function feedSite(raw: string, profiles = feedProfiles) {
  if (profiles.length === 0) return;
  let u: URL;
  try {
    u = new URL(raw);
  } catch {
    return;
  }
  return profiles.find(r => r.hosts.includes(u.hostname.toLowerCase().replace(/\.$/, '')));
}

export function feedAllowed(raw: string, profile: FeedRecipe) {
  let u: URL;
  try {
    u = new URL(raw);
  } catch {
    return false;
  }
  if (u.protocol !== 'https:' || u.port || u.username || u.password ||
      !profile.hosts.includes(u.hostname.toLowerCase()) || /^#!?\//.test(u.hash)) return false;
  const first = (u.pathname.split('/')[1] || '').toLowerCase();
  return profile.routes.some(r => (!r.startsWith('/:') || !profile.exclude.includes(first))
    && matchesPath(u.pathname, r));
}
