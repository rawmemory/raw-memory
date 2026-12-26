/** Read only the rendered transcript in a dedicated history tab. No provider
 * API, account storage, page JS, or interactions with the composer/menus. */
import { excludedMessage, hasVisibleStatus } from './ai_markdown';
import { HistoryProgress, historyFits, historyWindow, mergeTurnTime } from './ai_history_progress';
import { aiSession, privateAiView, readAiPage, type AiPage, type AiTurn } from './ai_sites';

const LOGIN = '[data-testid="login-button"],[data-testid="login-btn"],a[href="/auth/login"],form[action*="/login"]';
const LOADING = '[aria-busy="true"],[data-loading="true"],[role="progressbar"]';
const MORE = '[data-has-more="true"],[data-testid="load-more-messages"],' + LOADING;
const VIRTUAL = '[data-virtualized-turn],[data-virtualized="true"]';
const ROW = VIRTUAL + ',[data-talvt-turn-state],[data-testid^="conversation-turn-"],' +
  '[data-message-author-role],[data-message-role],[data-message-id][data-role],[data-user-message-bubble],[data-response-body]';
const sleep = (ms: number) => new Promise<void>(resolve => setTimeout(resolve, ms));

// Never follow links or act on arbitrary message text. A dedicated earlier
// messages control can be used only outside messages, forms and private UI.
function earlierMessages(root: Element) {
  const selector = 'button[data-testid="load-more-messages"]';
  if (!root.matches('main,[role="main"]') || !hasVisibleStatus(root, selector)) return null;
  const buttons = root.querySelectorAll<HTMLButtonElement>(selector);
  if (buttons.length !== 1) return null;
  const button = buttons[0];
  if (button.disabled || button.form || button.hasAttribute('formaction') ||
      button.closest(ROW + ',a,form,aside,nav,dialog,[role="dialog"],[contenteditable],[aria-disabled="true"]') ||
      !button.parentElement || excludedMessage(button.parentElement)) return null;
  const name = (button.getAttribute('aria-label') || button.textContent || '').trim();
  return /^(?:(?:load|show|see) (?:older|earlier|more|previous) messages|(?:加载|显示|查看)(?:较早|更早|更多|以前)的?消息)$/i
    .test(name) ? button : null;
}

function timeline(doc: Document) {
  const main = 'main,[role="main"]';
  const surfaces = [...doc.querySelectorAll(main)].filter(el => !el.parentElement?.closest(main));
  const visible = surfaces.filter(el => !excludedMessage(el));
  if (surfaces.length && visible.length !== 1) return null;
  const root = visible[0] ?? doc.body;
  if (!root) return null;
  const row = [...root.querySelectorAll(ROW)].find(el =>
    !excludedMessage(el) && !el.closest('[data-transcript-hidden="true"]'));
  if (!row) return null;
  // Don't scroll a nested code block or the adjacent history sidebar.
  let host = row.closest('[data-app-action-timeline-scroll]');
  for (let el = row.parentElement; !host && el; el = el.parentElement) {
    if (el.clientHeight && el.scrollHeight > el.clientHeight &&
        /^(auto|scroll|overlay)$/.test(doc.defaultView?.getComputedStyle(el).overflowY || '')) host = el;
  }
  host ??= doc.scrollingElement || doc.documentElement;
  const reverse = doc.defaultView?.getComputedStyle(host).flexDirection === 'column-reverse';
  return { root, host, reverse };
}

function sameWindow(a: AiTurn[], b: AiTurn[]) {
  return a.length === b.length && a.every((turn, i) => {
    const other = b[i];
    return turn.id === other.id && turn.role === other.role && turn.text === other.text &&
      turn.pending === other.pending && turn.at === other.at && turn.attachments === other.attachments &&
      turn.time_source === other.time_source && turn.time_conflict === other.time_conflict &&
      turn.truncated === other.truncated && JSON.stringify(turn.images) === JSON.stringify(other.images);
  });
}

// Background tabs throttle timers. Wake on a newly mounted row, with a
// bounded fallback for scrolling through a single, very tall message.
function scrollStep(host: Element, top: number) {
  return new Promise<void>(resolve => {
    const finish = () => {
      clearTimeout(timer);
      observer.disconnect();
      resolve();
    };
    const observer = new MutationObserver(records => {
      if (records.some(r => [...r.addedNodes].some(n => n instanceof Element &&
        (n.matches(ROW) || n.querySelector(ROW))))) finish();
    });
    const timer = setTimeout(finish, 200);
    observer.observe(host, {childList: true, subtree: true});
    host.scrollTop = top;
  });
}

// A downward suffix of the older window should overlap the newer one. Only
// native IDs are anchors. Two identical texts at different IDs are two turns.
function join(older: AiTurn[], newer: AiTurn[]): { turns: AiTurn[]; gap: boolean } {
  if (!newer.length || sameWindow(older, newer)) return { turns: older, gap: false };
  const positions = new Map(newer.map((t, i) => [t.id, i]));
  if (positions.has(undefined) || older.some(t => !t.id)) {
    // An ID-less sliding window cannot be aligned safely by text or by role.
    // Retain the larger single view rather than fabricate extra occurrences.
    return { turns: older.length > newer.length ? older : newer, gap: true };
  }
  const merged: AiTurn[] = [];
  let cursor = 0;
  let gap = false;
  for (const t of older) {
    const i = positions.get(t.id);
    if (i === undefined) {
      merged.push(t);
      continue;
    }
    const match = newer[i];
    if (i < cursor || t.role !== match.role || t.text !== match.text) throw Error('unreadable');
    if (i > cursor) gap = true;
    const chosen = mergeTurnTime(t, match);
    const previews = new Map((t.attachments === match.attachments ? match.images : chosen.images)?.map(p=>[p.position,p]));
    if (t.attachments === match.attachments) for (const p of t.images ?? []) previews.set(p.position,p);
    const sorted = [...previews.values()].sort((a,b) => a.position-b.position);
    if (sorted.reduce((size,p)=>size+p.png.length,0) > 384 * 1024) {
      gap = true;
      merged.push(...newer.slice(cursor, i), chosen);
    } else merged.push(...newer.slice(cursor, i), sorted.length ? {...chosen,images:sorted} : chosen);
    cursor = i + 1;
  }
  merged.push(...newer.slice(cursor));
  return { turns: merged, gap: gap || cursor === 0 };
}

export async function readHistoryThread(
  doc: Document,
  url: string,
  active: () => Promise<boolean>,
  images = false,
  blockedDomains: string[] = [],
): Promise<AiPage> {
  const session = aiSession(url);
  if (!session || new URL(url).origin !== 'https://chatgpt.com') throw Error('changed');
  const progress = new HistoryProgress();
  let checkedAt = -Infinity;
  async function check(force = false) {
    if (force || Date.now() - checkedAt >= 1000) {
      let timer: ReturnType<typeof setTimeout> | undefined;
      try {
        const allowed = await Promise.race([
          active(),
          new Promise<boolean>(resolve => { timer = setTimeout(() => resolve(false), 8000); }),
        ]);
        if (!allowed) throw Error('cancelled');
        checkedAt = Date.now();
      } finally {
        clearTimeout(timer);
      }
    }
    const current = new URL(doc.URL);
    if (/^\/(?:auth|login)(?:\/|$)/.test(current.pathname) || hasVisibleStatus(doc, LOGIN)) throw Error('login');
    if (current.origin !== 'https://chatgpt.com' || aiSession(doc.URL) !== session || privateAiView(doc)) {
      throw Error('changed');
    }
  }

  // A page load event may precede hydration or the first virtualized row.
  await check(true);
  const readyBy = Date.now() + 12_000;
  let view = timeline(doc);
  while (!view) {
    if (Date.now() >= readyBy) throw Error('unreadable');
    await sleep(250);
    await check();
    view = timeline(doc);
  }
  const { root, host, reverse } = view;
  const range = () => Math.max(0, host.scrollHeight - host.clientHeight);
  const position = () => reverse ? range() + host.scrollTop : host.scrollTop;
  const target = (top: number) => reverse ? top - range() : top;
  host.scrollTop = target(range());

  let turns: AiTurn[] = [];
  let title = '';
  let incomplete = false;
  let lastPosition = Infinity;
  let stalled = 0;
  let topSince = 0;
  let requestedAt = -1;
  let missingSince = 0;
  let pendingSince = 0;
  let step = false;
  for (;;) {
    if (!step) await sleep(turns.length ? 250 : 300);
    step = false;
    await check();
    if (!host.isConnected || !root.isConnected || excludedMessage(root) ||
        host.closest('[data-transcript-hidden="true"]')) throw Error('changed');
    if (progress.expired()) {
      if (!turns.length) throw Error('timeout');
      incomplete = true;
      break;
    }
    const page = historyWindow(() => readAiPage(doc, url, 'history-window', images, blockedDomains), !!turns.length);
    if (page === undefined) { incomplete = true; break; }
    if (!page) {
      missingSince ||= Date.now();
      if (Date.now() - missingSince >= (turns.length ? 4000 : 12_000)) throw Error('unreadable');
      continue;
    }
    missingSince = 0;
    if (page.turns.some(t => t.pending)) {
      pendingSince ||= Date.now();
      if (Date.now() - pendingSince < 4000) continue;
      incomplete = true;
    } else pendingSince = 0;
    const window = page.turns.filter(t => !t.pending);
    if (!window.length) throw Error('unreadable');
    const top = position();
    const prevCount = turns.length;
    const joined = join(window, turns);
    if (!historyFits(joined.turns)) {
      if (!turns.length) throw Error('limit');
      incomplete = true;
      break;
    }
    turns = joined.turns;
    // Do not lose an entire long conversation to a browser IPC size cap.
    if (images) {
      let remaining = 12 * 1024 * 1024;
      for (const turn of turns) {
        if (!turn.images) continue;
        const size = turn.images.reduce((total, p) => total + p.png.length, 0);
        if (size <= remaining) remaining -= size;
        else { delete turn.images; incomplete = true; }
      }
    }
    incomplete ||= page.incomplete || joined.gap;
    title = page.title || title;
    if (prevCount === 0 && top < range() - 2) {
      // Hydration may expand the scroll surface after the initial positioning.
      host.scrollTop = target(range());
      turns = [];
      continue;
    }
    progress.record(turns.length, range() - top);
    if (top <= 1) {
      // Give lazy loading a chance to prepend older rows and move the anchor.
      if (!topSince || turns.length !== prevCount) topSince = Date.now();
      const more = root.matches(MORE) || hasVisibleStatus(root, MORE);
      if (more && requestedAt !== turns.length && !root.matches(LOADING) && !hasVisibleStatus(root, LOADING)) {
        const button = earlierMessages(root);
        if (button) {
          await check(true);
          if (button !== earlierMessages(root)) throw Error('changed');
          requestedAt = turns.length;
          topSince = Date.now();
          button.click();
          continue;
        }
      }
      const unresolved = more || requestedAt === turns.length;
      if (Date.now() - topSince < (unresolved ? 4000 : 900)) continue;
      incomplete ||= unresolved;
      break;
    }
    topSince = 0;
    stalled = top >= lastPosition - 1 && turns.length === prevCount ? stalled + 1 : 0;
    if (stalled >= 3 || !host.clientHeight) {
      incomplete = true;
      break;
    }
    lastPosition = top;
    const next = Math.max(0, top - Math.max(1, Math.floor(host.clientHeight * 0.75)));
    await scrollStep(host, target(next));
    step = true;
  }
  await check(true);
  incomplete ||= turns[0].role !== 'user' || turns.at(-1)?.role !== 'assistant' ||
    (Boolean(root.querySelector(VIRTUAL)) && turns.some(t => !t.id));
  return { provider: 'chatgpt', session, title, turns, incomplete };
}
