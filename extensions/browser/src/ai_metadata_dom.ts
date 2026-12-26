/** Both worlds independently derive the ordered list of rendered targets.
 * Only numeric timestamps, slots and position counts cross the boundary. */
import { activeKimiSession, renderedKey } from './ai_rendered_keys';

export const META_EVENT = 'raw-memory:rendered-times:1';
export type Kind = 'm' | 's' | 'o';
export interface Target {
  el: Element;
  id: string;
  role?: 'user' | 'assistant';
}

const chatgptOrigins = new Set(['https://chatgpt.com', 'https://chat.openai.com']);

const threadSites: Record<string,string> = {
  'https://www.doubao.com':'doubao', 'https://doubao.com':'doubao',
  'https://www.kimi.com':'kimi', 'https://kimi.com':'kimi', 'https://kimi.moonshot.cn':'kimi',
  'https://www.qianwen.com':'qwen', 'https://qianwen.com':'qwen',
  'https://tongyi.aliyun.com':'qwen', 'https://chat.qwen.ai':'qwen',
};

export function metadataOrigin(origin: string) {
  return chatgptOrigins.has(origin) || Object.hasOwn(threadSites, origin);
}

const thread = /^\/(?:g\/g-[\w-]{1,180}\/)?c\/([\w-]{1,160})\/?$/;
const project = /^\/g\/g-[\w-]{1,180}\/project\/?$/;
const listPage = (path: string) => project.test(path) || /^\/settings\/archived-chats\/?$/.test(path);
const unsafe = '[hidden],[inert],[aria-hidden="true"],[contenteditable],form,[data-transcript-hidden="true"]';
const temporary = '[data-incognito="true"],[data-temporary-chat="true"],[data-share-view="true"],' +
  '[data-testid="temporary-chat-banner"],[data-testid="temporary-chat-toggle"][aria-pressed="true"]';

export function context(doc: Document, kind: Kind): string | undefined {
  const win = doc.defaultView;
  if (!win || win !== win.top || doc !== win.document) return;
  const u = new URL(win.location.href);
  if (!metadataOrigin(u.origin) || u.username || u.password || doc.querySelector(temporary) ||
      [...u.searchParams.keys()].some(key => /temp|private|share|incognito|mode|type/i.test(key))) return;
  if (kind === 'o' && threadSites[u.origin] !== 'doubao') return;
  if (threadSites[u.origin]) {
    if (kind === 's' || u.hash || (threadSites[u.origin] === 'kimi' && !activeKimiSession(doc, doc.URL))) return;
    const pattern = u.origin === 'https://chat.qwen.ai' ? /^\/c\/([\w-]{1,160})\/?$/ : /^\/chat\/([\w-]{1,160})\/?$/;
    const session = pattern.exec(u.pathname)?.[1];
    if (session && !/^(?:new|share|history|settings|workbench|incognito|private|temp|temporary|login)$/i.test(session)) return session;
    return;
  }
  const id = thread.exec(u.pathname)?.[1];
  if (kind === 'm') return u.hash ? undefined : id;
  if (u.hash && !/^#settings(?:\/|$)/i.test(u.hash)) return;
  return u.pathname === '/' || listPage(u.pathname) || id ? u.pathname : undefined;
}

function mounted(el: Element) {
  return el.isConnected && !el.closest(unsafe) &&
    (typeof el.checkVisibility !== 'function' || el.checkVisibility({checkVisibilityCSS: true}));
}

function units(doc: Document): Target[] {
  const result: Target[] = [];
  for (const el of doc.querySelectorAll('main [data-turn-key], [role="main"] [data-turn-key]')) {
    if (!mounted(el)) continue;
    for (const role of ['user','assistant'] as const) {
      const selector = role === 'user' ? '[data-accepted-prompt-id] [data-user-message-bubble="true"]'
        : '[data-chatgpt-assistant-response][data-final-response] [data-response-body]';
      const markers = el.querySelectorAll(selector);
      if (markers.length !== 1 || markers[0].closest('[data-turn-key]') !== el || !mounted(markers[0])) continue;
      const id = role === 'user' ? markers[0].closest('[data-accepted-prompt-id]')?.getAttribute('data-accepted-prompt-id')
        : markers[0].getAttribute('data-response-body');
      if (!id || !/^[\w-]{1,160}$/.test(id)) continue;
      const fields = el.querySelectorAll('[data-chatgpt-search-unit-key$=":' + role + '"][data-chatgpt-search-message-ids]');
      const refs = fields[0]?.getAttribute('data-chatgpt-search-message-ids');
      if (fields.length !== 1 || !refs || refs.length > 4096 || !refs.split(/\s+/).includes(id)) continue;
      const selected = fields[0].querySelector('[data-chatgpt-selection-message-id]')?.getAttribute('data-chatgpt-selection-message-id');
      if (role === 'assistant' && selected && selected !== id) continue;
      result.push({el, id, role});
    }
  }
  return result;
}

function threadUnits(doc: Document, site: string): Target[] {
  const result: Target[] = [];
  if (site === 'doubao') {
    for (const el of doc.querySelectorAll('[data-testid="message_content"][data-message-id]')) {
      const prompt = el.closest('[data-testid="send_message"]');
      const answer = el.closest('[data-testid="receive_message"]');
      const wrapper = prompt ?? answer;
      const id = el.getAttribute('data-message-id')!;
      if (!wrapper || (prompt && answer) || !mounted(el) || !/^\d{1,32}$/.test(id) ||
          wrapper.querySelectorAll('[data-testid="message_content"]').length !== 1) continue;
      result.push({el,id,role:prompt ? 'user' : 'assistant'});
    }
  } else if (site === 'kimi') {
    for (const el of doc.querySelectorAll('.chat-content-item[data-archer-id]')) {
      const user = el.matches('.chat-content-item-user');
      if (user === el.matches('.chat-content-item-assistant') || !mounted(el)) continue;
      const id = renderedKey(el, site, doc.location.hostname, user);
      if (id) result.push({el,id,role:user ? 'user' : 'assistant'});
    }
  } else if (site === 'qwen') {
    // createTime belongs to the selected answer only, never its question.
    for (const el of doc.querySelectorAll('[data-chat-answers-wrap]')) {
      if (!mounted(el) || !el.querySelector('.answer-common-card .qk-markdown')) continue;
      const id = renderedKey(el, site, doc.location.hostname, false);
      if (id) result.push({el,id,role:'assistant'});
    }
  }
  return result;
}

export function targets(doc: Document, kind: Kind): Target[] {
  const site = threadSites[doc.location.origin];
  if (site) return kind === 's' ? [] : threadUnits(doc,site);
  if (kind === 'm') return units(doc);
  const result: Target[] = [];
  const inMain = listPage(doc.location.pathname);
  for (const el of doc.querySelectorAll('a[href*="/c/"]')) {
    if (!mounted(el) || el.closest('[data-turn-key],[data-message-id]')) continue;
    if (!el.closest('[data-app-action-sidebar-scroll],#history,nav,aside,dialog,[role="dialog"]') &&
        !(inMain && el.closest('main,[role="main"]'))) continue;
    let url: URL;
    try { url=new URL(el.getAttribute('href')!, doc.URL); } catch { continue; }
    const id = thread.exec(url.pathname)?.[1];
    if (!id || url.origin !== doc.location.origin || url.username || url.password || url.search || url.hash) continue;
    const row = el.closest('[data-sidebar-archive-chatgpt-id],[data-conversation-id]');
    const claim = row?.getAttribute('data-sidebar-archive-chatgpt-id') || row?.getAttribute('data-conversation-id');
    if (!claim || claim === id) result.push({el, id});
  }
  return result;
}

export function validMs(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= Date.UTC(2022,0,1)
    && value <= Date.now();
}
