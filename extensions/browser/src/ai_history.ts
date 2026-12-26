/** Shared, deliberately small history contract. Never persist page text, titles,
 * cookies, user names or raw account identifiers in the checkpoint. */
import { backfillPath, type HistorySite } from './ai_backfill';
import { aiSession } from './ai_routes';
import { LOCAL_HUB, isLocalHubUrl } from './types';

export const HOME = 'https://chatgpt.com/';
export const ARCHIVED = 'https://chatgpt.com/settings/archived-chats';
export const LIMIT = 20_000;
export const HISTORY_KEY = 'raw_ai_history_v1';
export const HISTORY_ALARM = 'raw_ai_history_watch';
export const ACTIONS = ['status','start','pause','resume','refresh','rescan','retry','stop'] as const;
export type HistoryAction = typeof ACTIONS[number];
const phases = ['off','discovering','reading','paused','done','blocked'] as const;
export const reasons = ['','disabled','approval','offline','privacy','login','account','tab','changed','backoff',
  'list','unreadable','timeout','storage','cancelled','limit','partial','interrupted','invalid','busy','empty','stale'];
export const INVENTORIES = ['sidebar','normal','archived','project'] as const;
export type Inventory = typeof INVENTORIES[number];
export type ScanState = 'complete'|'visible'|'partial'|'unavailable';
export type Scan = Record<Inventory,ScanState>;
export interface HistoryStatus {
  extended?: boolean;
  sources?: Scan;
  counts?: Record<Inventory,number>;
  additional?: number;
  skipped?: number;
  phase: typeof phases[number];
  automatic: boolean;
  found: number;
  saved: number;
  partial: number;
  failed: number;
  pending: number;
  messages: number;
  undated: number;
  reason: string;
  updatedAt: number;
  scanned: boolean;
  errors?: Record<string,number>;
}

export function isHistoryStart(raw: string): boolean {
  try {
    const url = new URL(raw);
    if (url.origin !== new URL(HOME).origin || url.username || url.password || url.hash) return false;
    for (const key of url.searchParams.keys()) {
      if (/temp|incognito|private|share|mode|type/i.test(key)) return false;
    }
    return url.pathname === '/' || !!historyPath(url.pathname);
  } catch { return false; }
}

// Reconstruct the destination; never navigate to a URL supplied by a stored
// record, a message in the chat, or a redirect in the sidebar.
export function historyPath(path: string): string | null {
  if (typeof path !== 'string' || !/^\/(?:g\/g-[a-zA-Z0-9_-]{1,180}\/)?c\/[a-zA-Z0-9_-]{1,160}$/.test(path)) return null;
  return aiSession(new URL(path, HOME).href) ? path : null;
}

export function sessionKey(path: string) { return path.split('/').at(-1)!; }

export async function digest(value: string) {
  const result = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(value));
  return Array.from(new Uint8Array(result), b => b.toString(16).padStart(2, '0')).join('');
}

export interface Listing {
  path: string;
  revision?: number;
  /** Distinct from an absent date. A later overlap cannot clear conflicting evidence. */
  revisionConflict?: true;
  sources?: Inventory[];
}
export interface Entry extends Listing {
  pending: boolean;
  checkedAt?: number;
  skipped?: boolean;
  hash?: string;
  count?: number;
  undated?: number;
  partial?: boolean;
  error?: string;
}
export interface HistoryJob {
  anchor?: string;
  site?: HistorySite;
  version: 1;
  extended?: boolean;
  sources?: Scan;
  force?: boolean;
  scope: string;
  base: string;
  phase: HistoryStatus['phase'];
  reason: string;
  automatic: boolean;
  scanned: boolean;
  listing: boolean;
  updatedAt: number;
  entries: Entry[];
}
export function reasonOf(e: unknown, fallback = 'unreadable') {
  return e instanceof Error && e.message && reasons.includes(e.message) ? e.message : fallback;
}

const integer = (n: unknown) => typeof n === 'number' && Number.isSafeInteger(n) && n >= 0;
const hash = (v: unknown) => typeof v === 'string' && /^[a-f0-9]{64}$/.test(v);

export function validListing(e: Listing,site:HistorySite='chatgpt'): boolean {
  if (site!=='chatgpt') return !!e && !!backfillPath(site,e.path) && Object.keys(e).length===1;
  return !!e && !!historyPath(e.path) && (e.revision === undefined || integer(e.revision))
    && (e.revisionConflict === undefined || (e.revisionConflict === true && e.revision === undefined))
    && (e.sources === undefined || Array.isArray(e.sources) && e.sources.length > 0 &&
      e.sources.length <= INVENTORIES.length && e.sources.every(k=>INVENTORIES.includes(k))
      && new Set(e.sources).size === e.sources.length);
}

export function validScan(s?: Scan): s is Scan {
  return !!s && Object.keys(s).length === INVENTORIES.length && INVENTORIES.every(k =>
    ['complete','visible','partial','unavailable'].includes(s[k]));
}

export function validJob(x: unknown,site:HistorySite='chatgpt'): x is HistoryJob {
  const j = x as HistoryJob;
  if (!j || j.version !== 1 || !hash(j.scope) || typeof j.base !== 'string'
    || !LOCAL_HUB.test(j.base) || !isLocalHubUrl(j.base)
    || !phases.includes(j.phase) || j.phase === 'off' || !reasons.includes(j.reason)
    || typeof j.automatic !== 'boolean' || typeof j.scanned !== 'boolean' || typeof j.listing !== 'boolean'
    || (j.extended !== undefined && typeof j.extended !== 'boolean')
    || (j.force !== undefined && typeof j.force !== 'boolean')
    || (j.sources !== undefined && !validScan(j.sources))
    || !integer(j.updatedAt) || !Array.isArray(j.entries) || j.entries.length > LIMIT) return false;
  if (site==='chatgpt' ? (j.site!==undefined || j.anchor!==undefined)
    : (j.site!==site || !j.anchor || !backfillPath(site,j.anchor) || j.extended || j.sources)) return false;
  const ids = new Set<string>();
  return j.entries.every(e => {
    if (!e || typeof e.pending !== 'boolean') return false;
    if (site==='chatgpt' ? !validListing(e)
      : (!backfillPath(site,e.path) || e.revision!==undefined || e.revisionConflict!==undefined || e.sources!==undefined)) return false;
    if (ids.has(sessionKey(e.path))) return false;
    if ((e.checkedAt !== undefined && !integer(e.checkedAt)) ||
        (e.skipped !== undefined && typeof e.skipped !== 'boolean')) return false;
    if (!j.extended && e.sources?.some(s=>s!=='sidebar')) return false;
    ids.add(sessionKey(e.path));
    return (!('error' in e) || (e.error && reasons.includes(e.error)))
      && (e.hash === undefined || (hash(e.hash) && integer(e.count) && integer(e.undated)
        && e.undated! <= e.count! && typeof e.partial === 'boolean'))
      && (e.pending || !!e.hash || !!e.error);
  });
}

export function statusOf(j?: HistoryJob): HistoryStatus {
  const s: HistoryStatus = {phase:j?.phase ?? 'off',automatic:!!j?.automatic,updatedAt:j?.updatedAt ?? 0,
    found:j?.entries.length ?? 0, saved:0,partial:0,failed:0,pending:0,messages:0,undated:0,
    reason:j?.reason ?? '',scanned:!!j?.scanned,errors:{}};
  s.extended = !!j?.extended;
  s.skipped = 0;
  if (j?.sources) {
    s.sources = j.sources;
    s.counts = {sidebar:0,normal:0,archived:0,project:0};
    s.additional = 0;
  }
  for (const e of j?.entries ?? []) {
    if (s.counts && e.sources) {
      for (const kind of e.sources) s.counts[kind]++;
      if (!e.sources.includes('sidebar')) s.additional!++;
    }
    if (e.skipped && !e.pending && !e.error) s.skipped++;
    if (e.pending) s.pending++;
    else if (e.error) {
      s.failed++;
      s.errors![e.error] = (s.errors![e.error] ?? 0) + 1;
    } else if (e.hash) {
      s.saved++;
      s.messages += e.count!;
      s.undated += e.undated!;
      if (e.partial) s.partial++;
    }
  }
  return s;
}

/** Only a reliable revision can short-circuit loading a conversation. When
 * the site supplies none, recheck the page and compare its content digest. */
export function plan(discovered: Listing[], prior: Entry[], exhausted: boolean, force = false,site:HistorySite='chatgpt'): Entry[] {
  const now = Date.now();
  const old = new Map(prior.map(e => [sessionKey(e.path), e]));
  const result = new Map<string, Entry>();
  for (const item of discovered) {
    if (!validListing(item,site)) throw Error('list');
    const key = sessionKey(item.path);
    if (result.has(key)) continue;
    const prev = old.get(key);
    // Listing timestamps can lag behind a conversation. Re-read hot sessions,
    // periodically revalidate cold ones, and give undated evidence another chance.
    const age = now - (prev?.checkedAt ?? 0);
    const recent = item.revision && now - item.revision < 30 * 60_000;
    const stale = !prev?.checkedAt || age < 0 || age >= (prev.undated ? 2 : 7) * 86_400_000;
    const unchanged = !force && !recent && !stale && !!prev && !!prev.hash && prev.path === item.path && !prev.error && !prev.partial
      && !prev.pending && !!item.revision && prev.revision === item.revision;
    const entry = {...prev, path:item.path, pending:!unchanged, skipped:unchanged};
    if (item.sources) entry.sources = [...item.sources];
    else delete entry.sources;
    if (item.revision) entry.revision = item.revision;
    else delete entry.revision;
    result.set(key,entry);
  }
  // A truncated listing is not proof of removal. Retain unprocessed work
  // without deleting any previously stored evidence.
  if (!exhausted) for (const [id,e] of old) if (!result.has(id)) {
    const retained = {...e,skipped:false};
    delete retained.sources; // Not observed during this scan, even though the prior receipt is still valid.
    result.set(id,retained);
  }
  if (result.size > LIMIT) throw Error('limit');
  return Array.from(result.values());
}
