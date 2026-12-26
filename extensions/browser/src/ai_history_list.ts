import { sidebarRevisions } from './ai_metadata';
import { digest, historyPath, HOME, LIMIT, sessionKey, type Listing } from './ai_history';

export const sleep = (ms: number) => new Promise<void>(resolve => setTimeout(resolve, ms));

// Read only the rendered shell's scope. Account and workspace changes require
// a new explicit start. Never fall back to a display name, cookies or tokens.
export async function historyAccount(doc: Document): Promise<string> {
  const root = doc.documentElement;
  const user = root.getAttribute('data-theme-user-id');
  const account = root.getAttribute('data-theme-account-id');
  const valid = (s: string | null) => !!s && /^[a-zA-Z0-9_-]{8,128}$/.test(s)
    && !/^(anonymous|guest|undefined|logged-out|null|signed-out)$/i.test(s);
  if (!valid(user) || !valid(account)) throw Error('login');
  return digest(JSON.stringify(['history-v1', user, account]));
}

function visible(el: Element) {
  if (el.closest('[hidden],[inert],[aria-hidden="true"],main,[role="main"],form,dialog,[contenteditable]')) return false;
  for (let p: Element | null = el; p; p = p.parentElement) {
    const css = p.ownerDocument.defaultView?.getComputedStyle(p);
    if (css?.display === 'none' || css?.visibility === 'hidden' || css?.contentVisibility === 'hidden') return false;
  }
  return true;
}

function sidebar(doc: Document) {
  for (const selector of ['[data-app-action-sidebar-scroll]', '#history', 'aside nav', 'nav[aria-label]']) {
    const list = [...doc.querySelectorAll<HTMLElement>(selector)].find(el =>
      visible(el) && (el.matches('[data-app-action-sidebar-scroll],#history') || el.querySelector('a[href*="/c/"]')));
    if (!list) continue;
    let scroller = list;
    for (let p: HTMLElement | null = list; p && p !== doc.body; p = p.parentElement) {
      if (/(auto|scroll)/.test(doc.defaultView?.getComputedStyle(p).overflowY || '')) {
        scroller = p;
        break;
      }
    }
    return {list, scroller};
  }
}

export function historyLink(a: HTMLAnchorElement): Listing | null {
  const href = a.getAttribute('href');
  if (!href || a.closest('main, [role="main"],[contenteditable],form,[aria-hidden="true"],[hidden],[inert]')) return null;
  let url: URL;
  try { url = new URL(href, HOME); } catch { return null; }
  if (url.origin !== new URL(HOME).origin || url.username || url.password || url.search || url.hash) return null;
  const path = historyPath(url.pathname.replace(/\/$/, ''));
  if (!path) return null;
  const row = a.closest('[data-sidebar-archive-chatgpt-id], [data-conversation-id]');
  const id = row?.getAttribute('data-sidebar-archive-chatgpt-id') || row?.getAttribute('data-conversation-id');
  if (id && sessionKey(path) !== id) return null;
  // A relative date or title isn't a version. Only explicit conversation
  // modification timestamps are suitable for skipping an unchanged thread.
  const stamp = (row || a).getAttribute('data-updated-at') || '';
  const revision = /^\d{13}$/.test(stamp) ? Number(stamp) :
    /^\d{4}-\d\d-\d\dT.*(?:Z|[+-]\d\d:\d\d)$/.test(stamp) ? Date.parse(stamp) : NaN;
  return revision > 0 && revision <= Date.now() ? {path,revision} : {path};
}

export interface Discovery {
  sources?: import('./ai_history').Scan;
  items: Listing[];
  exhausted: boolean;
  reason: string;
}

export async function discoverHistory(doc: Document, active: () => Promise<boolean>,
  progress: (items: Listing[]) => Promise<void>, wait = sleep): Promise<Discovery> {
  const found = new Map<string,Listing>();
  const seen = new WeakMap<HTMLAnchorElement,string>();
  const start = Date.now();
  let quiet = 0;
  let bottom = '';
  let sent = 0;
  let initialized = false;
  let observedSidebar = false;
  let requestedAt = -1;
  let busySince = 0;
  const result = (exhausted: boolean, reason: string): Discovery => ({items:[...found.values()], exhausted, reason});
  for (let round = 0; round < 1600; round++) {
    if (!await active()) throw Error('cancelled');
    const view = sidebar(doc);
    if (!view) {
      if (observedSidebar || round > 24) throw Error('list');
      await wait(420);
      continue;
    }
    observedSidebar = true;
    const {list,scroller} = view;
    if (!initialized) {
      initialized = true;
      if (scroller.scrollTop > 0) {
        scroller.scrollTop = 0;
        await wait(400);
        continue;
      }
    }
    const before = found.size;
    let revisions: Map<string,number> | undefined;
    for (const a of list.querySelectorAll<HTMLAnchorElement>('a[href]')) {
      const href = a.getAttribute('href')!;
      if (seen.get(a) === href) continue;
      const item = historyLink(a);
      if (!item) continue;
      seen.set(a,href);
      const id = sessionKey(item.path);
      const revision = (revisions ??= sidebarRevisions(doc)).get(id);
      const saved = found.get(id);
      const versions = new Set([saved?.revision,revision,item.revision].filter(Boolean));
      if (saved?.revisionConflict || versions.size>1) {
        delete item.revision;
        item.revisionConflict=true;
      } else if (revision) item.revision = revision;
      found.set(id,item);
      if (found.size >= LIMIT) return result(false,'limit');
    }
    if ((!sent && found.size) || found.size >= sent + 50) {
      const items = [...found.values()];
      await progress(items.slice(sent));
      sent = items.length;
    }
    const height = scroller.scrollHeight;
    const max = Math.max(0, height - scroller.clientHeight);
    const atBottom = max - scroller.scrollTop <= 2;
    const busy = !!list.querySelector('[aria-busy="true"], [role="progressbar"], [data-loading="true"]');
    if (atBottom && busy && before === found.size) {
      busySince ||= Date.now();
      if (Date.now() - busySince > 15_000) return result(false,'timeout');
    } else busySince = 0;
    if (atBottom && !busy) {
      const key = [height,found.size,list.querySelectorAll('a').length].join('-');
      quiet = key === bottom && before === found.size ? quiet+1 : 0;
      bottom = key;
      if (quiet >= 4 && found.size) {
        const more = [...list.querySelectorAll<HTMLElement>('button, [role="button"]')].find(e =>
          !e.closest('a,[role="listitem"],[data-sidebar-cycle-item]') &&
          /^(load more (chats|conversations)|show more (chats|conversations)|加载更多(聊天|对话)|显示更多(聊天|对话))$/i
            .test((e.getAttribute('aria-label') || e.textContent || '').trim()) && visible(e));
        if (!more) {
          const collapsed = list.querySelector('[data-app-action-sidebar-section-collapsed="true"]');
          return result(!collapsed, collapsed ? 'partial' : '');
        }
        if (requestedAt === found.size) return result(false,'partial');
        requestedAt = found.size;
        more.click();
        quiet = 0;
      }
    } else {
      quiet = 0;
      if (!atBottom) scroller.scrollTop = Math.min(max,scroller.scrollTop + Math.max(1,Math.floor(scroller.clientHeight * 0.75)));
    }
    if (!found.size && round > 28 && atBottom && !busy) throw Error('empty');
    if (Date.now() - start > 170_000) return result(false,'timeout');
    await wait(atBottom ? 720 : 280);
  }
  return result(false,'limit');
}
