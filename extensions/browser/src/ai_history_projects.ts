import { HOME, LIMIT, sessionKey, type Listing } from './ai_history';
import { historyLink, sleep } from './ai_history_list';
import { sidebarRevisions } from './ai_metadata';
import { privateAiView } from './ai_sites';

const SIDEBAR = '[data-app-action-sidebar-scroll]';
const PROJECT = '[data-app-action-sidebar-project-row]';
const EXPANDABLE = PROJECT + '[data-sidebar-project-mode="chatgpt"][data-sidebar-project-expandable="true"]';
const GROUP = '[data-chatgpt-project-conversation-drop-target]';
const LIST = '[data-sidebar-archive-list]';
const THREAD = '[data-sidebar-archive-chatgpt-id]';
const TOGGLE = 'button[type="button"][data-sidebar-row-label][data-interactive-row-button][aria-expanded]';
const UNSAFE = 'main,[role="main"],form,dialog,[role="dialog"],[contenteditable],[hidden],[inert],' +
  '[aria-hidden="true"],[data-turn-key],[data-message-id]';
const projectId = (row: Element) => row.getAttribute('data-app-action-sidebar-project-id') || '';

function visible(el: Element) {
  if (!el.isConnected || el.closest(UNSAFE)) return false;
  if (typeof el.checkVisibility === 'function') return el.checkVisibility({checkVisibilityCSS:true});
  for (let node: Element | null = el; node; node = node.parentElement) {
    const css = node.ownerDocument.defaultView?.getComputedStyle(node);
    if (css?.display === 'none' || css?.visibility === 'hidden') return false;
  }
  return true;
}

function allowed(button: HTMLButtonElement) {
  return visible(button) && !button.form && !button.disabled &&
    !button.closest('a,' + THREAD + ',[role="menu"],[role="menuitem"]') &&
    !button.matches('[aria-disabled="true"],[aria-busy="true"],[aria-haspopup],[formaction],[popovertarget],[commandfor]');
}

function controls(sidebar: Element, id: string) {
  const rows = sidebar.querySelectorAll(EXPANDABLE + '[data-app-action-sidebar-project-id="' + id + '"]');
  if (rows.length !== 1) return;
  const row = rows[0];
  const group = row.closest(GROUP);
  if (!group || !sidebar.contains(group) || group.querySelectorAll(PROJECT).length !== 1) return;
  const buttons = row.querySelectorAll<HTMLButtonElement>(TOGGLE);
  if (buttons.length !== 1 || !allowed(buttons[0])) return;
  const expanded = buttons[0].getAttribute('aria-expanded');
  if (expanded !== 'true' && expanded !== 'false') return;
  return {group, toggle:buttons[0], expanded:expanded === 'true'};
}

function moreButtons(group: Element) {
  return [...group.querySelectorAll<HTMLButtonElement>('button')].filter(el =>
    el.closest(GROUP) === group && !el.closest(PROJECT + ',' + THREAD + ',a') &&
    /^(展开显示|show more)$/i.test((el.innerText || el.textContent || '').trim()) && visible(el));
}

/** Read rendered project groups only. The managed tab may expand known list
 * controls, never follow a link or act on arbitrary text in a conversation. */
export async function discoverProjects(doc: Document, active: () => Promise<boolean>,
  progress: (items: Listing[]) => Promise<void>, wait = sleep,
): Promise<{items:Listing[]; state:'visible'|'partial'|'unavailable'}> {
  const check = async () => {
    if (!await active()) throw Error('cancelled');
    if (!doc.defaultView || doc.defaultView !== doc.defaultView.top ||
        doc.location.href !== HOME || privateAiView(doc)) throw Error('changed');
  };
  await check();
  const sidebars = [...doc.querySelectorAll(SIDEBAR)].filter(visible);
  if (sidebars.length !== 1) return {items:[],state:'unavailable'};
  const sidebar = sidebars[0];
  const rows = [...sidebar.querySelectorAll(EXPANDABLE)];
  if (!rows.length) return {items:[],state:'unavailable'};
  const ids = new Set<string>();
  let partial = false;
  for (const row of rows) {
    const id = projectId(row);
    if (!/^g-[\w-]{1,180}$/.test(id) || !visible(row) || ids.has(id)) partial = true;
    else ids.add(id);
  }

  const found = new Map<string,Listing>();
  const deadline = Date.now() + 90_000;
  let rounds = 0;
  const capped = () => Date.now() >= deadline || rounds >= 500 || found.size >= LIMIT;

  async function read(id: string) {
    const seen = new Set<string>();
    let requested = -1;
    let idle = 0;
    let stable = 0;
    while (!capped() && idle < 14) {
      rounds++;
      await wait(350);
      await check();
      const view = controls(sidebar,id);
      if (!view) return false;
      const {group} = view;
      const lists = [...group.querySelectorAll(LIST)].filter(visible);
      idle++;
      if (!view.expanded || lists.length !== 1) continue;
      const list = lists[0];
      const before = seen.size;
      const fresh: Listing[] = [];
      for (const anchor of list.querySelectorAll<HTMLAnchorElement>('a[href*="/c/"]')) {
        const owner = anchor.closest(THREAD);
        const item = historyLink(anchor);
        if (anchor.closest(GROUP) !== group || !owner || !list.contains(owner) ||
            !item?.path.startsWith('/g/' + id + '/c/') || !visible(anchor)) {
          partial = true;
          continue;
        }
        const key = sessionKey(item.path);
        if (key !== owner.getAttribute('data-sidebar-archive-chatgpt-id')) {
          partial = true;
          continue;
        }
        seen.add(key);
        if (seen.size > before && !found.has(key)) {
          const entry = {...item, sources:['project' as const]};
          found.set(key,entry);
          fresh.push(entry);
          if (found.size >= LIMIT) break;
        }
      }
      if (fresh.length) {
        const updates = sidebarRevisions(doc);
        for (const entry of fresh) {
          const version = updates.get(sessionKey(entry.path));
          if (version && entry.revision && version !== entry.revision) {
            delete entry.revision;
            entry.revisionConflict = true;
          } else if (version) entry.revision = version;
        }
        await check();
        await progress(fresh);
        await check();
      }
      if (seen.size > before) idle = stable = 0;
      if (capped()) return false;
      // Re-bind after asynchronous permission checks or a render.
      const current = controls(sidebar,id);
      if (!current?.expanded || current.group !== group || !group.contains(list)) continue;
      if (!seen.size || seen.size === requested ||
          group.querySelector('[aria-busy="true"],[role="progressbar"],[data-loading="true"]')) {
        stable = 0;
        continue;
      }
      const more = moreButtons(group);
      if (!more.length) {
        if (++stable >= 3) return true;
        continue;
      }
      stable = 0;
      const button = more[0];
      if (more.length !== 1 || !allowed(button) ||
          !button.matches('[type="button"][aria-disabled="false"][aria-busy="false"]')) return false;
      requested = seen.size;
      button.click();
    }
    return false;
  }

  for (const id of ids) {
    await check();
    if (capped()) { partial = true; break; }
    const start = controls(sidebar,id);
    if (!start) { partial = true; continue; }
    if (!start.expanded) start.toggle.click();
    if (!await read(id)) partial = true;
    // A thrown account/ownership/permission failure must not trigger a click,
    // even for cleanup. Only collapse a group opened by this invocation.
    if (!start.expanded) {
      await check();
      const current = controls(sidebar,id);
      if (current?.expanded) current.toggle.click();
    }
  }
  await check();
  return {items:[...found.values()], state:partial ? 'partial' : 'visible'};
}
