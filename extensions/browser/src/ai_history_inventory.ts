import { ARCHIVED, HOME, LIMIT, historyPath, sessionKey, validListing, type Listing,
  type Scan, type ScanState } from './ai_history';
import { sleep, type Discovery } from './ai_history_list';
import { sidebarRevisions } from './ai_metadata';
import { privateAiView } from './ai_routes';

// Joining lists is independent of pagination. Never trust a route, arbitrary
// extra fields or a date conflict as permission to skip reading a conversation.
export function unionLists(...parts: Listing[][]): Listing[] {
  const items = new Map<string, Listing>();
  const conflict = new Set<string>();
  for (const group of parts) for (const row of group) {
    if (!validListing(row)) throw Error('list');
    const key = sessionKey(row.path);
    const prev = items.get(key);
    const path = prev?.path.startsWith('/g/') ? prev.path : row.path;
    if (row.revisionConflict || (prev?.revision && row.revision && row.revision !== prev.revision)) conflict.add(key);
    const revision = conflict.has(key) ? undefined : prev?.revision ?? row.revision;
    const sources = [...new Set([...(prev?.sources ?? []), ...(row.sources ?? [])])];
    items.set(key,{path,...(conflict.has(key) ? {revisionConflict:true as const} : {}),
      ...(revision ? {revision} : {}),...(sources.length ? {sources} : {})});
    if (items.size > LIMIT) throw Error('limit');
  }
  return [...items.values()];
}

export type RenderedList = {items:Listing[]; state:Exclude<ScanState,'complete'>};
export function mergeDiscovery(side:Discovery, extra:{items:Listing[];sources:Omit<Scan,'sidebar'>},
  projects:RenderedList): Discovery {
  const sources:Scan = {...extra.sources,sidebar:side.exhausted ? 'visible' : side.items.length ? 'partial':'unavailable'};
  const sidebar = side.items.map(item=>({...item,sources:['sidebar' as const]}));
  const direct = new Set(extra.items.filter(x=>x.sources?.includes('project')).map(x=>sessionKey(x.path)));
  if (sources.project !== 'complete' || projects.items.some(x=>!direct.has(sessionKey(x.path)))) {
    if (projects.state === 'visible') sources.project = 'visible';
    else if (projects.state === 'partial' || sources.project === 'complete') sources.project = 'partial';
  }
  return {...side,items:unionLists(sidebar,extra.items,projects.items),sources};
}

export function mergeArchive(list:Discovery, archive:RenderedList): Discovery {
  if (!list.sources) throw Error('stale');
  const sources = {...list.sources};
  const existing = new Set(list.items.filter(x=>x.sources?.includes('archived')).map(x=>sessionKey(x.path)));
  if (sources.archived !== 'complete' || archive.items.some(x=>!existing.has(sessionKey(x.path)))) {
    if (archive.state === 'visible') sources.archived = 'visible';
    else if (archive.state === 'partial' || sources.archived === 'complete') sources.archived = 'partial';
  }
  const gap = Object.values(sources).some(x=>x === 'partial'||x === 'unavailable');
  return {...list,items:unionLists(list.items,archive.items),sources,reason:list.reason || (gap?'partial':'')};
}

// Settings is a separate read-only destination, never a legal source for a
// conversation body. In particular, do not click an archive management action.
export async function discoverArchived(doc:Document, active:()=>Promise<boolean>,
  progress:(items:Listing[])=>Promise<void>, wait=sleep):Promise<RenderedList> {
  const seen = new Map<string,Listing>();
  const end = Date.now()+60_000;
  let last = '', quiet = 0, partial = false;
  const result = (state:RenderedList['state'])=>({items:[...seen.values()],state});
  for (let step=0; step<500 && Date.now()<end; step++) {
    if (!await active()) throw Error('cancelled');
    if (!doc.defaultView || doc.defaultView.top !== doc.defaultView ||
        doc.location.href !== ARCHIVED || privateAiView(doc)) throw Error('changed');
    const roots = doc.querySelectorAll<HTMLElement>('main');
    const root = roots[0];
    if (roots.length!==1 || !root.querySelector('input')) {
      if (step>=20) break;
      await wait(350);
      continue;
    }
    if ([...root.querySelectorAll('input')].some(input=>input.value)) return result('partial');
    const fresh:Listing[] = [];
    let revisions: Map<string,number> | undefined;
    const links = root.querySelectorAll<HTMLAnchorElement>('a[href*="/c/"]');
    for (const a of links) {
      if (a.closest('[hidden],[inert],[aria-hidden=true],dialog,form,[contenteditable],[data-turn-key],nav,aside') ||
          a.checkVisibility?.({checkVisibilityCSS:true})===false) continue;
      const raw = a.getAttribute('href');
      let url:URL;
      try { url = new URL(raw ?? '',HOME); } catch { partial=true;continue; }
      const path = historyPath(url.pathname);
      if (!path || url.origin!==new URL(HOME).origin || url.username || url.password || url.search || url.hash) {
        partial = true;
        continue;
      }
      const id = sessionKey(path);
      if (seen.has(id)) continue;
      const revision = (revisions ??= sidebarRevisions(doc)).get(id);
      const entry:Listing = {path,sources:['archived'],...(revision ? {revision} : {})};
      seen.set(id,entry);
      fresh.push(entry);
      if (seen.size>=LIMIT) return result('partial');
    }
    if (fresh.length) await progress(fresh);
    const busy = !!root.querySelector('[aria-busy=true],[role=progressbar],[data-loading=true]');
    if (!links.length && step>=20 && !busy) break;
    let scroll = doc.scrollingElement || root;
    for (let e=links[0]?.parentElement; e; e=e.parentElement) {
      if (/(auto|scroll)/.test(doc.defaultView.getComputedStyle(e).overflowY)) {scroll=e;break;}
    }
    const max = Math.max(0,scroll.scrollHeight-scroll.clientHeight);
    const key = [seen.size,links.length,max].join(':');
    if (scroll.scrollTop+2>=max && seen.size && !busy) {
      quiet = last===key ? quiet+1 : 0;
      last=key;
      if (quiet>=4) {
        const more = [...root.querySelectorAll('button')].some(b=>
          !b.disabled && /^(next( page)?|load more( chats)?|下一页|加载更多|展开显示)$/i.test(
            (b.getAttribute('aria-label')||b.textContent||'').trim()));
        return result(more || partial?'partial':'visible');
      }
    } else {
      quiet=0;
      if (max) scroll.scrollTop=Math.min(max,scroll.scrollTop+Math.max(1,scroll.clientHeight*0.75));
    }
    await wait(420);
  }
  return result(seen.size?'partial':'unavailable');
}
