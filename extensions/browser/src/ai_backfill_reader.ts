/** One previously selected conversation, in a dedicated extension tab. Move
 * only the transcript viewport. Never follow a link or click page controls. */
import { backfillSite, type OtherSite } from './ai_backfill';
import { scanOrdered } from './ai_doubao_scan';
import { HistoryProgress, historyFits, historyWindow, mergeTurnTime } from './ai_history_progress';
import { excludedMessage, hasVisibleStatus } from './ai_markdown';
import {
  HISTORY_MAX_TURNS, aiSession, privateAiView, readAiPage, type AiPage, type AiTurn,
} from './ai_sites';
import { containsInlineSecret, isAiDomainBlocked } from './sanitizer';

const ROW: Record<OtherSite, string> = {
  kimi: '.chat-content-item,.segment-user,.segment-assistant',
  qwen: '[data-chat-list-key],.qwen-chat-message,[class*="messageRow-"],[class*="questionItem-"],[class*="answerItem-"],.qk-markdown',
  yuanbao: '.agent-chat__list__item,[data-conv-idx]',
  'gemini-web': '.conversation-container,user-query,model-response,user-query-content,model-response-content,message-content',
  doubao: '[data-testid="send_message"],[data-testid="receive_message"],[data-testid="message_content"]',
  'deepseek-web': '.ds-message,.ds-user-message,.ds-assistant-message,.ds-assistant-message-main-content',
  'claude-web': '[data-testid="transcript-row"],[data-testid="user-message"],[data-testid="assistant-message"],.font-claude-message,.cds-user-message-body',
};
const LOGIN = '[data-testid="login-button"],[data-testid="login-btn"],form[action*="/login"]';
const MORE = '[data-has-more="true"],[aria-busy="true"],[role="progressbar"],[data-loading="true"],[data-testid="load-more-messages"]';
const SCROLLER = '.scroller[class*="v_list_scroller-"],.chat-detail-main,.agent-chat__list__content,.agent-chat__list,.message-list-container,' +
  '.message-list-scroll-container,.message-list-content-container,infinite-scroller,' +
  '[data-virtuoso-scroller="true"],[data-testid="transcript-list"]';
const wait = (ms: number) => new Promise<void>(resolve => setTimeout(resolve, ms));

function transcript(doc: Document, provider: OtherSite) {
  // Find a scrollable ancestor of an actual row, not a code pane inside
  // an answer, a cached transcript, or the independently scrolling sidebar.
  const selectors = ROW[provider] + ',[data-message-role],[data-message-id][data-role]';
  const row = [...doc.querySelectorAll(selectors)].find(el =>
    !el.closest('pre,code,blockquote') && !excludedMessage(el));
  if (!row) return;
  const root = row.closest('main,[role="main"]') ?? doc.body;
  let host: Element | undefined;
  const item = provider === 'doubao' ? row.closest('.v_list_row') : null;
  for (let el = (item ?? row).parentElement; el; el = el.parentElement) {
    const style = doc.defaultView?.getComputedStyle(el);
    if (!el.clientHeight || el.scrollHeight <= el.clientHeight) continue;
    if (/^(auto|scroll|overlay)$/.test(style?.overflowY || style?.overflow || '')) {
      host = el;
      break;
    }
    if (!host && el.matches(SCROLLER)) host = el;
  }
  host ??= doc.scrollingElement ?? doc.documentElement;
  return {root, host, reverse:doc.defaultView?.getComputedStyle(host).flexDirection === 'column-reverse'};
}

function key(t: AiTurn, provider: string) {
  if (t.id) return 'id:' + t.id;
  if (t.rendered_index !== undefined) return 'position:' + t.rendered_index;
  if (t.rendered_key) return 'row:' + t.rendered_key + (provider === 'qwen' ? ':' + t.role : '');
  if (t.pair) return 'pair:' + t.pair + ':' + t.role;
}

function reconcile(a: AiTurn, b: AiTurn, doubao: boolean, conflicts: Set<string>): AiTurn {
  if (a.role !== b.role) throw Error('unreadable');
  const result = mergeTurnTime(a, b);
  if (a.text !== b.text) {
    if (!doubao || !a.id) throw Error('unreadable');
    // Only a stable, completed extension of the exact previous prefix can
    // supersede it. Never pick by length for edits, rewrites or mixed cards.
    if (!a.text.startsWith(b.text) || a.attachments !== b.attachments ||
        result.time_conflict || a.truncated || b.truncated) conflicts.add(a.id);
  }
  if (a.attachments === b.attachments && (b.images?.length ?? 0) > (a.images?.length ?? 0)) result.images = b.images;
  return result;
}

// Windows arrive from newest to oldest. A repeated body is never an anchor.
// Only an observed superset can clear a previous window's missing prefix.
function merge(older: AiPage, newer: AiPage, conflicts:Set<string>): AiPage | null {
  const next = older.turns, prior = newer.turns;
  const id = (t: AiTurn) => key(t, older.provider);
  const positions = new Map(prior.map((t, i) => [id(t), i]));
  if (positions.has(undefined) || next.some(t => !id(t))) return null;
  const absolute = next[0].rendered_index !== undefined;
  if (absolute !== (prior[0].rendered_index !== undefined)) throw Error('unreadable');
  const turns: AiTurn[] = [];
  let cursor = 0, overlap = 0, gap = false, unmatched=false, ambiguous=false;
  for (const turn of next) {
    const i = positions.get(id(turn));
    if (i === undefined) {
      if (overlap && cursor < prior.length) gap = true;
      unmatched=true;
      turns.push(turn);
      continue;
    }
    if (i < cursor) throw Error('unreadable');
    if (i > cursor) {
      if (unmatched) ambiguous=true;
      gap = true;
      turns.push(...prior.slice(cursor, i));
    }
    turns.push(reconcile(turn, prior[i], older.provider === 'doubao', conflicts));
    unmatched=false;
    cursor = i + 1;
    overlap++;
  }
  turns.push(...prior.slice(cursor));
  // Without a verifiable prefix/suffix overlap, concatenating windows
  // could duplicate a row that acquired a native ID during hydration.
  if (!absolute && (!overlap || (gap && (older.provider!=='doubao' || ambiguous ||
      (unmatched && cursor<prior.length))))) return null;
  if (absolute) {
    turns.sort((a, b) => a.rendered_index! - b.rendered_index!);
    gap ||= turns.some((t, i) => t.rendered_index !== i);
  }
  return {...older, turns, incomplete:older.incomplete || gap || !overlap ||
    (overlap !== prior.length && newer.incomplete)};
}

// The virtual list can briefly render a row before its body or its role.
// Do not use a partial paint as a new window just because its scrollTop moved.
function mountedRowsReady(host: Element, page: AiPage) {
  const ids = new Set(page.turns.map(t => t.id));
  const rows = host.querySelectorAll('.v_list_row [data-testid="message_content"]');
  for (const row of rows) {
    if (excludedMessage(row) || row.closest('pre,code,blockquote')) continue;
    const id = row.getAttribute('data-message-id');
    if (!id || !ids.has(id)) return false;
  }
  return true;
}

// A virtual list may keep distant media rows mounted below the current
// window. Their presence is not evidence of a continuous suffix. Compare
// only the band around the viewport and let successive bands overlap.
export function nearbyTurns(host:Element,page:AiPage) {
  const frame=host.getBoundingClientRect();
  if (!frame.height || !page.turns.every(t=>t.id)) return page;
  const nodes=host.querySelectorAll('.v_list_row [data-testid="message_content"][data-message-id]');
  const order=new Map<string,number>();
  let measured = false;
  for (const node of nodes) {
    const row=node.closest('.v_list_row')!;
    if (excludedMessage(row) || node.closest('pre,code,blockquote')) continue;
    const id=node.getAttribute('data-message-id')!, box=row.getBoundingClientRect();
    if (box.height) measured = true;
    if (box.height && box.bottom>frame.top-frame.height/2 && box.top<frame.bottom+frame.height/2) {
      if (order.has(id)) return {...page,incomplete:true};
      order.set(id,box.top);
    }
  }
  if (!order.size) return measured ? null : page;
  const turns=page.turns.filter(t=>order.has(t.id!)).sort((a,b)=>order.get(a.id!)!-order.get(b.id!)!);
  if (!turns.length) return null;
  return {...page,turns,incomplete:page.incomplete || turns.length!==order.size};
}

function boundPreviews(page: AiPage) {
  let remaining = 12 * 1024 * 1024;
  for (const t of page.turns) {
    const bytes = t.images?.reduce((n, p) => n + p.png.length, 0) ?? 0;
    if (bytes > remaining) { delete t.images; page.incomplete = true; }
    else remaining -= bytes;
  }
}

export async function readBackfillThread(
  doc: Document, url: string, check: () => Promise<boolean>, images = false, blockedDomains: string[] = [],
): Promise<AiPage> {
  const provider = backfillSite(url), session = aiSession(url);
  if (!provider || !session) throw Error('changed');
  if (isAiDomainBlocked(url, blockedDomains)) throw Error('disabled');
  const progress = new HistoryProgress();
  let checkedAt = -Infinity;
  async function guard(force = false) {
    if (force || Date.now() - checkedAt >= 1000) {
      let timer: ReturnType<typeof setTimeout> | undefined;
      try {
        const timeout = new Promise<boolean>(resolve => { timer = setTimeout(() => resolve(false), 8000); });
        if (!await Promise.race([check(), timeout])) throw Error('cancelled');
        checkedAt = Date.now();
      } finally { clearTimeout(timer); }
    }
    if (doc.URL !== url || privateAiView(doc)) throw Error('changed');
    if (hasVisibleStatus(doc, LOGIN)) throw Error('login');
  }

  await guard(true);
  const readyBy = Date.now() + 12_000;
  let view = transcript(doc, provider);
  while (!view) {
    if (Date.now() >= readyBy) throw Error('unreadable');
    await wait(250);
    await guard();
    view = transcript(doc, provider);
  }
  let {root, host, reverse} = view;
  const range = () => Math.max(0, host.scrollHeight - host.clientHeight);
  const position = () => reverse ? range() + host.scrollTop : host.scrollTop;
  const move = (n: number) => { host.scrollTop = reverse ? n - range() : n; };
  move(range());

  // Doubao restores its anchor (occasionally the entire tail) after each
  // fetch. Expand the list before stitching it. This pass reads only layout
  // and native IDs, never message bodies or attachment previews.
  const anchors = new Set<string>();
  let tail: string | undefined;
  async function preload() {
    let bottom = true, stamp = '', since = 0, height = range();
    for (;;) {
      await wait(500);
      await guard();
      if (!host.isConnected || excludedMessage(root) || excludedMessage(host)) throw Error('changed');
      if (progress.expired()) return false;
      const extent = range(), top = position();
      if (extent > height + Math.max(1, host.clientHeight / 4)) {
        height = extent;
        progress.record(anchors.size, height);
      }
      if (bottom ? top < extent - 2 : top > 1) {
        move(bottom ? extent : 0);
        stamp = '';
        continue;
      }
      const frame = host.getBoundingClientRect();
      const rows = host.querySelectorAll('.v_list_row [data-testid="message_content"][data-message-id]');
      const ids: {id:string; top:number}[] = [];
      for (const row of rows) {
        if (excludedMessage(row) || row.closest('pre,code,blockquote')) continue;
        const box = row.closest('.v_list_row')!.getBoundingClientRect();
        if (frame.height && (!box.height || box.bottom <= frame.top || box.top >= frame.bottom)) continue;
        const id = row.getAttribute('data-message-id');
        if (id && /^[A-Za-z0-9_-]{1,160}$/.test(id) && !containsInlineSecret(id)) {
          ids.push({id, top:box.top});
        }
      }
      ids.sort((a,b) => a.top-b.top);
      const more = root.matches(MORE) || hasVisibleStatus(root, MORE);
      const signature = JSON.stringify([extent, more, ids.map(row => row.id)]);
      if (stamp !== signature) { stamp = signature; since = Date.now(); }
      const stable = Date.now() - since;
      if (stable < 1000) continue;
      if (!ids.length) {
        if (stable >= 4000) return false;
        continue;
      }
      if (bottom || (stable >= 2500 && !more)) {
        for (const row of ids) anchors.add(row.id);
        if (anchors.size > HISTORY_MAX_TURNS) return false;
        progress.record(anchors.size, height);
      }
      if (bottom) {
        tail = ids.at(-1)!.id;
        bottom = false;
        stamp = '';
        move(0);
        continue;
      }
      // A round number can justify waiting longer. It does not establish
      // that another page exists or that the current one is complete.
      if (stable >= (more || rows.length % 20 === 0 ? 25_000 : 15_000)) return !more;
    }
  }

  let result: AiPage | undefined;
  const doubao = provider === 'doubao';
  let dropped = false, preloaded = false;
  const conflicts = new Set<string>();
  let missing = 0, pending = 0, lastDistance = 0, stalled = 0;
  let settled = '', since = 0, bottomTries = 0, corrections = 0;
  let savedTop = false, pollMs = 250;
  let bridge: {page: AiPage; distance: number; attempts: number} | undefined;
  for (;;) {
    await wait(pollMs);
    pollMs = 250;
    await guard();
    if (!host.isConnected || excludedMessage(root) || excludedMessage(host)) throw Error('changed');
    if (progress.expired()) {
      if (!result) throw Error('timeout');
      result.incomplete = true;
      break;
    }
    // The first row often mounts before the list has any overflow.
    if (!result && !range()) {
      const updated = transcript(doc, provider);
      if (updated && updated.host !== host) {
        ({root, host, reverse} = updated);
        move(range());
        settled = '';
        continue;
      }
    }
    if (doubao && !preloaded && !result && range() && host.matches('.scroller') && host.querySelector('.v_list_row')) {
      preloaded = true;
      dropped = !await preload();
      await guard(true);
      progress.beginScan();
      // A virtual list may expose the loaded order separately from the DOM.
      // Read only mounted bodies and use that order to locate remaining gaps.
      const ordered = !reverse && await scanOrdered(doc, host,
        () => readAiPage(doc, url, 'history-window', images, blockedDomains), async () => {
          await guard();
          if (!host.isConnected || excludedMessage(root) || excludedMessage(host)) throw Error('changed');
        }, progress);
      if (ordered) {
        await guard(true);
        for (const turn of ordered.turns) if (turn.id) anchors.delete(turn.id);
        ordered.incomplete ||= dropped || anchors.size > 0;
        return ordered;
      }
      move(range());
      settled = '';
      continue;
    }
    const top = position(), distance = range() - top;
    const step = Math.max(1, Math.floor(host.clientHeight * 0.75));
    // A virtual list can snap back to its tail, with or without a prepend.
    // Resume at the last verified band relative to the tail. No new rows
    // are accepted until their IDs overlap again.
    if (doubao && result && top > 1 && lastDistance - distance > 2 && (distance <= 1 ||
        lastDistance - distance > host.clientHeight / 2)) {
      if (++corrections > 12) { result.incomplete = true; break; }
      move(Math.max(0, range() - lastDistance));
      settled = '';
      continue;
    }
    const full = historyWindow(() => readAiPage(doc, url, 'history-window', images, blockedDomains), !!result);
    if (full === undefined) {
      if (!result) throw Error('limit');
      result.incomplete = true;
      break;
    }
    const page = doubao && full ? nearbyTurns(host, full) : full;
    if (!page) {
      missing ||= Date.now();
      if (Date.now() - missing >= (doubao ? 9000 : 4000) && (result || Date.now() >= readyBy)) {
        if (!result || !doubao) throw Error('unreadable');
        result.incomplete = true;
        break;
      }
      settled = '';
      continue;
    }
    missing = 0;
    if (page.turns.some(t => t.pending)) {
      pending ||= Date.now();
      if (Date.now() - pending < 4000) { settled = ''; continue; }
      page.turns = page.turns.filter(t => !t.pending);
      if (!page.turns.length) throw Error('unreadable');
      page.incomplete = true;
    } else pending = 0;

    // Initial hydration can move the bottom or render a stale band there.
    // Let the original tail remount before accepting the first window.
    if (!result && (top < range() - 2 || (tail && !page.turns.some(turn => turn.id === tail))) &&
        bottomTries < (doubao ? 12 : 4)) {
      bottomTries++;
      if (top < range() - 2) move(range());
      settled = '';
      continue;
    }
    if (!result && top < range() - 2) dropped = true;
    if (!result || top <= 1 || doubao) {
      // Doubao can restore the old anchor several seconds after reaching the
      // top. Both the transcript and its scroll geometry must settle again.
      const more = root.matches(MORE) || hasVisibleStatus(root, MORE);
      const ready = !doubao || mountedRowsReady(host, full!);
      const stamp = JSON.stringify([Math.round(top),range(),more,ready,
        page.turns.map(t => [key(t, provider), t.role, t.text, t.at, t.time_source, t.time_conflict, t.attachments])]);
      if (stamp !== settled) { settled = stamp; since = Date.now(); savedTop = false; }
      const stable = Date.now() - since;
      // The first full page can appear idle for several seconds before a
      // prepend. Page size is a reason to wait longer, never proof of coverage.
      const fullBatch = doubao && top <= 1 && (full!.turns.length % 20 === 0 ||
        new Set([...(result?.turns ?? []), ...page.turns].map(t => t.id)).size % 20 === 0);
      const minimum = doubao && top <= 1 ? (more || !ready || fullBatch ? 25_000 : 15_000)
        : doubao && result ? (!ready || more ? 1200 : 450) : !ready || more ? 4000 : 1600;
      if (stable < minimum) {
        // At a quiet edge, sample on the authorization heartbeat instead of
        // re-reading every mounted row four times per second.
        if (doubao && top <= 1 && stable >= 500) pollMs = 1000;
        // A prepend can unmount this band before the longer end-of-list
        // wait expires. Keep a settled overlap without declaring completion.
        if (doubao && top <= 1 && result && stable >= 2500 && !savedTop && ready && !more && !bridge) {
          savedTop = true;
          const joined = merge(page, result, conflicts);
          if (joined && historyFits(joined.turns)) {
            result = joined;
            boundPreviews(result);
            lastDistance = distance;
            progress.record(result.turns.length, distance);
          }
        }
        continue;
      }
      if (more || !ready) page.incomplete = true;
    }
    const count = result?.turns.length;
    let candidate = page;
    let revisit: number | undefined;
    if (result) {
      const joined = merge(page, result, conflicts);
      if (joined) {
        candidate = joined;
        if (bridge) {
          const linked = merge(bridge.page, joined, conflicts);
          if (linked) candidate = linked;
          // Return to the detached band even on success. Scrolling another
          // full step from the midpoint could skip a short edge row.
          if (!linked && (bridge.attempts >= 4 || distance >= bridge.distance - 1)) {
            result.incomplete = true;
            break;
          }
          revisit = bridge.distance;
          if (linked) bridge = undefined;
        }
      } else if (doubao && page.turns.every(t => t.id) && result.turns.every(t => t.id)) {
        // Hold a disjoint window while seeking an intermediate overlap.
        // Never infer adjacency from scrolling direction or repeated text.
        if (!bridge) bridge = {page, distance, attempts: 0};
        else if (distance < bridge.distance) {
          const extended = merge(bridge.page, page, conflicts);
          if (extended && historyFits(extended.turns)) {
            bridge.page = extended;
            boundPreviews(extended);
          } else dropped = true;
        }
        if (++bridge.attempts > 4 || distance <= lastDistance + 2) {
          result.incomplete = true;
          break;
        }
        move(Math.max(0, range() - (distance + lastDistance) / 2));
        settled = '';
        continue;
      } else {
        dropped = true;
        if (page.turns.length < result.turns.length) candidate = result;
      }
      if (!historyFits(candidate.turns)) { result.incomplete = true; break; }
    }
    result = candidate;
    boundPreviews(result);
    progress.record(result.turns.length, distance);
    settled = '';
    if (revisit !== undefined) {
      lastDistance = distance;
      move(Math.max(0, range() - revisit));
      continue;
    }
    if (top <= 1) break;
    stalled = distance <= lastDistance + 1 && result.turns.length === count ? stalled + 1 : 0;
    if (stalled >= (doubao ? 10 : 3) || !host.clientHeight) { result.incomplete = true; break; }
    if (!stalled) corrections = 0;
    lastDistance = distance;
    move(Math.max(0, top - step));
  }
  await guard(true);
  if (conflicts.size) {
    result.turns=result.turns.filter(t=>!t.id || !conflicts.has(t.id));
    if (!result.turns.length) throw Error('unreadable');
    result.incomplete=true;
  }
  for (const turn of result.turns) if (turn.id) anchors.delete(turn.id);
  result.incomplete ||= anchors.size > 0 || dropped || position() > 1 || result.turns[0].role !== 'user' || result.turns.at(-1)?.role !== 'assistant'
    || (hasVisibleStatus(root, '[data-virtualized="true"],[data-virtualized-turn]') && result.turns.some(t => !key(t, provider)));
  return result;
}
