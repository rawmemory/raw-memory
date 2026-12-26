import { HOME, LIMIT, historyPath, type Listing } from './ai_history';
import { privateAiView } from './ai_sites';

/** Only called inside the opt-in, managed list tab. No session bootstrap, token
 * handling, page-supplied links or cross-origin redirects. A site that requires
 * extra credentials is unavailable, never an empty inventory. */
type Source = 'normal' | 'archived' | 'project';
interface SourceListing extends Listing { sources: Source[] }
type Coverage = Record<Source, 'complete' | 'partial' | 'unavailable'>;
type Row = Record<string, unknown>;
type Page = Row & { items: unknown[] };
type Transport = (url: string, init: RequestInit) => Promise<Response>;

const PAGE = 100;
const MAX_PAGE_BYTES = 2 * 1024 * 1024;
const isObject = (x: unknown): x is Row => !!x && typeof x === 'object' && !Array.isArray(x);
const natural = (n: unknown): n is number => typeof n === 'number' && Number.isSafeInteger(n) && n >= 0;

function revision(raw: unknown): number | undefined {
  if (typeof raw === 'string' && /^\d{10}(?:\.\d+)?$|^\d{13}$/.test(raw)) raw = Number(raw);
  const ms = typeof raw === 'number' ? Math.floor(raw < 1e11 ? raw * 1000 : raw) :
    typeof raw === 'string' && /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)$/.test(raw)
      ? Date.parse(raw) : NaN;
  return ms >= Date.UTC(2022, 0) && ms <= Date.now() ? ms : undefined;
}

// Bound actual bytes after decompression, including responses without a length.
async function jsonPage(response: Response, charge: (n: number) => boolean): Promise<Page | null> {
  if (!response.body || !/^application\/json(?:\s*;|$)/i.test(response.headers.get('Content-Type') || '') ||
    Number(response.headers.get('Content-Length')) > MAX_PAGE_BYTES) return null;
  const reader = response.body.getReader();
  const decoder = new TextDecoder('utf-8', {fatal:true});
  let body = '';
  let bytes = 0;
  for (;;) {
    const {done, value} = await reader.read();
    if (done) break;
    bytes += value.length;
    if (!charge(value.length) || bytes > MAX_PAGE_BYTES) return null;
    body += decoder.decode(value, {stream:true});
  }
  const data: unknown = JSON.parse(body + decoder.decode());
  if (!isObject(data) || !Array.isArray(data.items) || data.items.length > 1000) return null;
  return data as Page;
}

export async function discoverSources(doc: Document, active: () => Promise<boolean>,
  progress: (items: Listing[]) => Promise<void>, transport: Transport = fetch,
  wait = (ms: number) => new Promise<void>(resolve => setTimeout(resolve, ms)),
): Promise<{items: Listing[]; sources: Coverage}> {
  const sources: Coverage = {normal:'unavailable', archived:'unavailable', project:'unavailable'};
  const found = new Map<string, SourceListing>();
  const conflicting = new Set<string>();
  const gaps = new Set<Source>();
  let stopped = false;
  const deadline = Date.now() + 90_000;
  let requests = 0;
  let remaining = 32 * 1024 * 1024;

  const check = async () => {
    if (!await active()) throw Error('cancelled');
    if (!doc.defaultView || doc.defaultView.top !== doc.defaultView || doc.location.href !== HOME ||
        privateAiView(doc)) throw Error('changed');
  };

  const read = async (source: Source, path: string, params: Record<string, string>): Promise<Page | null> => {
    if (stopped) return null;
    if (requests) await wait(200);
    await check();
    const left = deadline - Date.now();
    if (requests >= 300 || left <= 0) {
      stopped = true;
      return null;
    }
    requests++;
    const url = HOME + 'backend-api/' + path + '?' + new URLSearchParams(params);
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), Math.min(10_000, left));
    let page: Page | null = null;
    let backoff = false;
    try {
      const response = await transport(url, {
        method:'GET', mode:'same-origin', credentials:'same-origin', redirect:'error',
        cache:'no-store', referrerPolicy:'no-referrer', signal:controller.signal,
      });
      backoff = response.status === 429 || response.status === 503;
      if (response.redirected || (response.url && response.url !== url) ||
          [401, 403, 429, 503].includes(response.status)) {
        stopped = true;
      } else if (response.status === 200) {
        page = await jsonPage(response, n => {
          remaining -= n;
          if (remaining < 0) stopped = true;
          return !stopped;
        });
      }
    } catch {
      // Do not propagate URLs, page text or third-party errors into checkpoints.
      stopped = true;
    } finally {
      clearTimeout(timer);
      controller.abort();
    }
    await check(); // Includes account, managed-tab lease and consent after I/O.
    if (backoff) throw Error('backoff'); // Do not proceed to managed tabs while the site asks us to wait.
    if (page) sources[source] = 'partial';
    return page;
  };

  const add = async (source: Source, rows: unknown[]) => {
    const added: Listing[] = [];
    for (const row of rows) {
      if (!isObject(row) || typeof row.id !== 'string' || !historyPath('/c/' + row.id) ||
          row.is_temporary_chat || row.is_temporary || row.is_incognito || row.is_deleted ||
          row.is_visible === false || row.is_private || row.is_share || row.is_shared ||
          (source !== 'project' && row.is_archived != null && row.is_archived !== (source === 'archived'))) {
        gaps.add(source);
        continue;
      }
      const id = row.id;
      const old = found.get(id);
      const next = revision(row.update_time);
      const item: SourceListing = {path:'/c/' + id, sources:[...new Set([...(old?.sources ?? []), source])]};
      // Contradictory list metadata cannot justify skipping the actual chat.
      if (old?.revision && next && old.revision !== next) conflicting.add(id);
      if (conflicting.has(id)) item.revisionConflict = true;
      else if (next || old?.revision) item.revision = next || old?.revision;
      if (!old && found.size >= LIMIT) {
        stopped = true;
        break;
      }
      found.set(id, item);
      if (!old) added.push(item);
    }
    if (added.length) await progress(added);
  };

  async function ordinary(source: 'normal' | 'archived') {
    let offset = 0;
    const seen = new Set<string>();
    while (!stopped) {
      const page = await read(source, 'conversations', {
        offset:String(offset), limit:String(PAGE), order:'updated',
        is_archived:String(source === 'archived'), hide_snorlax:'false',
      });
      if (!page || (page.offset != null && page.offset !== offset) ||
          (page.total != null && !natural(page.total))) return;
      const {items} = page;
      const prev = seen.size;
      for (const row of items) {
        if (isObject(row) && typeof row.id === 'string') seen.add(row.id);
      }
      await add(source, items);
      if (stopped || (items.length && seen.size === prev)) return;
      offset += items.length;
      // The list's "total" can be just a next-page hint, not a global count.
      const more = page.has_more === true || (natural(page.total) && page.total > offset);
      if (!items.length && more) return;
      if (!more && (items.length < PAGE || page.has_more === false)) {
        if (!gaps.has(source)) sources[source] = 'complete';
        return;
      }
    }
  }

  // Walk both levels of project cursors. A project page overlapping the main
  // list says nothing about the rest of that project's conversations.
  const projects = new Set<string>();
  async function walk(project?: string): Promise<boolean> {
    const seen = new Set<string>();
    let cursor = project ? '0' : '';
    while (!stopped) {
      const page = project
        ? await read('project', 'gizmos/' + project + '/conversations', {cursor, limit:'50'})
        : await read('project', 'gizmos/snorlax/sidebar', {conversations_per_gizmo:'0', ...(cursor ? {cursor} : {})});
      if (!page) return false;
      if (project) {
        await add('project', page.items);
      } else {
        for (const row of page.items) {
          const data = isObject(row) && isObject(row.gizmo) ? row.gizmo.gizmo : undefined;
          const id = isObject(data) ? data.id : undefined;
          if (typeof id !== 'string' || !/^g-[\w-]{1,180}$/.test(id)) gaps.add('project');
          else projects.add(id);
        }
      }
      const next = page.cursor;
      if (next == null) return !stopped && page.has_more !== true;
      if (!page.items.length || (!natural(next) && (typeof next !== 'string' || !/^[!-~]{1,1024}$/.test(next)))) return false;
      seen.add(cursor);
      cursor = String(next);
      if (seen.has(cursor)) return false;
    }
    return false;
  }

  await ordinary('normal');
  await ordinary('archived');
  let entire = await walk();
  for (const id of projects) {
    if (stopped) break;
    if (!await walk(id)) entire = false;
  }
  if (!stopped && entire && !gaps.has('project')) sources.project = 'complete';
  await check();
  // Some authenticated pages return empty 200 responses to ambient requests.
  // Without any corroborating result we cannot distinguish that from an empty account.
  if (!found.size) {
    for (const key of ['normal','archived','project'] as const) {
      if (sources[key] === 'complete') sources[key] = 'unavailable';
    }
  } else if (sources.normal === 'complete' &&
    ![...found.values()].some(item => item.sources.includes('normal')) &&
    doc.querySelector('[data-app-action-sidebar-scroll] a[href*="/c/"]')) {
    sources.normal = 'partial';
  }
  return {items:[...found.values()], sources};
}
