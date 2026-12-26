/** A list is evidence only inside the site's own navigation surface. Links in
 * a transcript, a shared card or page search results are never work items. */
import { digest, LIMIT, sessionKey, type Listing } from './ai_history';
import { backfillPath, ordinaryQuery, siteHome, type OtherSite } from './ai_backfill';
import { sleep, type Discovery } from './ai_history_list';

interface Layout {list:string; row:string; avatar?:string}
const layouts:Record<OtherSite,Layout> = {
  kimi: {list:'.next-sidebar-history-list',row:'.next-sidebar-history-item a.next-sidebar-history-item__link[href]',
    avatar:'.user-profile-trigger img.user-avatar'},
  qwen: {list:'.sider-scrollbar',row:'div[data-session-id]',avatar:'.bg-pc-sidebar img.object-cover'},
  yuanbao: {list:'.yb-nav__content .yb-recent-conv-list',row:'.yb-recent-conv-list__item[data-conversation-id]',
    avatar:'.yb-common-nav__ft__avatar img'},
  doubao: {list:'[data-testid="flow_chat_sidebar"] [data-testid="chat_list_wrapper"]',
    row:'a[class*="conversation-item"][href]',avatar:'img[data-testid="chat_header_avatar_button"]'},
  'gemini-web': {list:'conversations-list',row:'a[href]',avatar:'img.mavatar-image'},
  'claude-web': {list:'nav, [data-testid="sidebar"], aside',row:'a[href^="/chat/"],a[href^="https://claude.ai/chat/"]'},
  'deepseek-web': {list:'nav,aside,[data-testid="sidebar"],[class*="sidebar" i]',
    row:'a[href^="/a/chat/s/"],a[href^="https://chat.deepseek.com/a/chat/s/"]'},
};
const excluded = '[hidden],[inert],[aria-hidden="true"],main,[role="main"],form,dialog,[contenteditable],article,'+
  'pre,code,[data-message-id],[data-message-role],[data-chat-list-key],.chat-content-item,[data-conv-idx]';
function visible(el:Element) {
  const blocker=el.closest(excluded);
  // Gemini wraps the entire shell, including navigation, in main.chat-app.
  if (blocker && !(blocker.matches('main.chat-app') && el.closest('side-navigation-content, bard-sidenav'))) return false;
  for (let node:Element|null=el;node;node=node.parentElement) {
    const style=el.ownerDocument.defaultView?.getComputedStyle(node);
    if (style?.visibility==='hidden' || style?.display==='none' || style?.contentVisibility==='hidden') return false;
  }
  return true;
}

export function sidebarPath(site:OtherSite,el:Element):string|null {
  let path:string;
  if (site==='qwen') {
    const id=el.getAttribute('data-session-id');
    if (!id || !/^[\w-]+$/.test(id)) return null;
    path='/chat/'+id;
  } else if (site==='yuanbao') {
    const agent=el.getAttribute('dt-agent-id'),id=el.getAttribute('data-conversation-id');
    if (!agent || !id || el.getAttribute('dt-cid')!==id) return null;
    path='/chat/'+agent+'/'+id;
  } else {
    try {
      const raw=el.getAttribute('href');
      if (!raw || !/^(?:\/[^/]|https:\/\/)/.test(raw) || /[\\\s#%]/.test(raw) || raw.includes('..')) return null;
      const u=new URL(raw,siteHome(site));
      if (u.origin+'/'!==siteHome(site) || u.username || u.password || u.hash || !ordinaryQuery(site,u)) return null;
      path=u.pathname;
      const key=el.closest('[data-chat-drag-id]')?.getAttribute('data-chat-drag-id');
      if (key && key!==sessionKey(path)) return null;
    } catch { return null; }
  }
  return backfillPath(site,path);
}
function view(doc:Document,site:OtherSite,inventory=false) {
  const full=inventory && site==='kimi' && doc.URL==='https://www.kimi.com/chat/history';
  const {list,row}=full ? {list:'.history .group-list-container',row:'.history-item-container a.history-link[href]'}:layouts[site];
  const root=[...doc.querySelectorAll<HTMLElement>(list)].find(el=>visible(el) && el.querySelector(row));
  if (!root) return;
  const rows=[...root.querySelectorAll(row)].filter(el=>visible(el));
  const paths=rows.map(el=>sidebarPath(site,el));
  let pane=root;
  for (let n:HTMLElement|null=root;n && n!==doc.body;n=n.parentElement) {
    const css=doc.defaultView?.getComputedStyle(n);
    if (n.clientHeight && /auto|scroll|overlay/.test(css?.overflowY||css?.overflow||'')) {
      pane=n;
      if (n.scrollHeight>n.clientHeight) break;
    }
  }
  return {root,pane,paths};
}

// Profile pictures can be defaults. Require a previously visible personal
// sidebar entry as well. Never load an avatar, hash query tokens or read storage.
function profile(doc:Document,site:OtherSite) {
  const sel=layouts[site].avatar;
  if (!sel) return '';
  const imgs=[...doc.querySelectorAll<HTMLImageElement>(sel)].filter(img=>
    // Decorative account avatars can be hidden from the accessibility tree.
    img.parentElement && visible(img.parentElement) && doc.defaultView?.getComputedStyle(img).display!=='none');
  if (imgs.length!==1) return null;
  try {
    const u=new URL(imgs[0].src);
    return u.protocol==='https:' && !u.username && !u.password ? u.origin+u.pathname : null;
  } catch {return null;}
}
export async function bindSidebar(doc:Document,site:OtherSite,anchor?:string,expected?:string) {
  const v=view(doc,site), id=profile(doc,site);
  const chosen=anchor ?? v?.paths.find(p=>!!p);
  if (!v || !chosen) throw Error(anchor?'account':'empty');
  if (!v.paths.includes(chosen) || id===null) throw Error('account');
  const scope=await digest(JSON.stringify(['sidebar-v1',site,id,chosen]));
  if (expected && scope!==expected) throw Error('account');
  return {scope,anchor:chosen,check:()=>{
    // Never switch to a replacement navigation tree, even if the site reused
    // a default profile picture. A recycled anchor requires a fresh binding.
    const root=[...doc.querySelectorAll(layouts[site].list)].find(el=>visible(el) && el.querySelector(layouts[site].row));
    if (root!==v.root || id!==profile(doc,site) ||
        ![...root.querySelectorAll(layouts[site].row)].some(el=>sidebarPath(site,el)===chosen && visible(el))) {
      throw Error('account');
    }
  }};
}

export async function discoverSidebar(doc:Document,site:OtherSite,check:()=>Promise<boolean>,
    progress:(items:Listing[])=>Promise<void>,wait=sleep):Promise<Discovery> {
  const found=new Map<string,Listing>();
  const result=(reason=''):Discovery=>({items:[...found.values()],exhausted:!reason,reason});
  let gaps=false, last='', quiet=0, sent=0,stableSince=0;
  const deadline=Date.now()+150_000;
  for (let step=0;step<1200 && Date.now()<deadline;step++) {
    if (!await check()) throw Error('cancelled');
    const v=view(doc,site,true);
    if (!v) {
      if (step<24 && !found.size) {await wait(450);continue;}
      throw Error('list');
    }
    const {root,pane,paths}=v;
    if (site==='kimi' && doc.URL==='https://www.kimi.com/chat/history') {
      // Union the two lists by validated path. Either can be shorter.
      paths.push(...(view(doc,site)?.paths??[]));
    }
    if (!found.size && pane.scrollTop>0) {
      pane.scrollTop=0;
      await wait(400);
      continue;
    }
    for (const path of paths) {
      if (!path) { gaps=true; continue; }
      const key=sessionKey(path);
      const prior=found.get(key);
      if (prior && prior.path!==path) throw Error('list');
      found.set(key,{path});
      if (found.size>=LIMIT) return result('limit');
    }
    if ((!sent && found.size) || found.size>=sent+50) {
      await progress([...found.values()].slice(sent));
      sent=found.size;
    }
    const max=Math.max(0,pane.scrollHeight-pane.clientHeight);
    const busy=!!root.querySelector('[aria-busy="true"],[role="progressbar"],[data-loading="true"]');
    const key=[max,pane.scrollTop,found.size,paths.length].join(':');
    quiet=last===key&&!busy ? quiet+1:0;
    if (!quiet) stableSince=Date.now();
    last=key;
    if (max-pane.scrollTop<=2) {
      const loadingEdge=root.querySelector('.hy-infinity-load');
      // Background tabs can hydrate the next page several seconds after
      // reaching the edge. Count wall time as well as unchanged snapshots.
      const grace=loadingEdge || site==='gemini-web' || site==='doubao' || site==='kimi' ? 15_000:6000;
      if (quiet>=5 && Date.now()-stableSince>=grace) {
        if (loadingEdge) gaps=true;
        if (!found.size) throw Error('empty');
        if (root.querySelector('[data-has-more="true"],[aria-expanded="false"][data-section]')) gaps=true;
        return result(gaps?'partial':'');
      }
    } else {
      if (quiet>=5) return result('partial');
      pane.scrollTop=Math.min(max,pane.scrollTop+Math.max(1,Math.floor(pane.clientHeight*0.8)));
    }
    await wait(max-pane.scrollTop<=2?750:350);
  }
  return result('timeout');
}
