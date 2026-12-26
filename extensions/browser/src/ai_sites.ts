/** Rendered messages only. Optional metadata annotates verified DOM IDs but
 * can never supply a body. The worker independently verifies route identity. */
import { activeKimiSession, keyedQwenHost, renderedKey } from './ai_rendered_keys';
import { messageTimes } from './ai_metadata';
import { excludedMessage, hasVisibleStatus, limitText, turnBody } from './ai_markdown';
import { redactInlineSecrets } from './sanitizer';
import { aiSession, aiSite, HISTORY_MAX_CHARS, HISTORY_MAX_TURNS, privateAiView, QWEN_GO_PATH, safeId } from './ai_routes';
export { aiSession, aiSite, AI_HOSTS, HISTORY_MAX_CHARS, HISTORY_MAX_TURNS, privateAiView } from './ai_routes';

export interface AiTurn {
  role: 'user' | 'assistant';
  text: string;
  id?: string;
  /** Stable rendered question/answer pair. Not a native message ID. */
  pair?: string;
  /** Zero-based rendered order verified against the route. Never a message ID. */
  rendered_index?: number;
  /** Stable list-relative order for a native row in an authorized historical scan. */
  history_index?: number;
  /** Observed UI row or question/answer group, independent of native IDs. */
  rendered_key?: string;
  at?: number;
  time_source?: 'dom' | 'rendered';
  time_conflict?: true;
  pending?: boolean;
  attachments?: number;
  images?: {position:number; png:string}[];
  truncated?: boolean;
}

export interface AiPage {
  provider: string;
  session: string;
  title: string;
  turns: AiTurn[];
  /** Known gaps only. A rendered view is never proof of complete remote history. */
  incomplete: boolean;
}

// Author markers are positive evidence. Never assume alternating roles or
// classify every unknown bubble as a user prompt.
interface Adapter {
  user: string;
  assistant: string;
  row?: string;
}

// In the virtualized transcript, the accessibility headings, reasoning blocks
// and actions are siblings of the message. Only the accepted prompt bubble
// and final response body contain the authored text.
const CHATGPT_PROMPT = '[data-accepted-prompt-id] [data-user-message-bubble="true"]';
const CHATGPT_ANSWER = '[data-chatgpt-assistant-response][data-final-response] [data-response-body]';
const SITES: Record<string, Adapter> = {
  chatgpt: {
    user: '[data-message-author-role="user"], ' + CHATGPT_PROMPT,
    assistant: '[data-message-author-role="assistant"], ' + CHATGPT_ANSWER,
    row: '[data-testid^="conversation-turn-"], [data-talvt-turn-state]',
  },
  'claude-web': {
    user: '[data-testid="user-message"], [data-perf-row="human"] .cds-user-message-body',
    assistant: '[data-testid="assistant-message"], [data-cds="AssistantMessage"], .font-claude-message',
    row: '[data-testid="transcript-row"]',
  },
  'gemini-web': {
    user: 'user-query, user-query-content, .conversation-container .query-text',
    assistant: 'model-response, model-response-content, structured-content-container.model-response-text, message-content',
    row: '.conversation-container',
  },
  'deepseek-web': {
    user: '.ds-user-message, .ds-message.d29f3d7d, .ds-message .d29f3d7d, .ds-message [class*="user-message"]',
    assistant: '.ds-assistant-message-main-content, .ds-assistant-message',
    row: '.ds-message, [data-testid="ds-message"]',
  },
  doubao: {
    user: '[data-testid="send_message"], [data-testid="message_content"].justify-end, .justify-end > [data-testid="message_content"]',
    assistant: '[data-testid="receive_message"], [data-testid="message_content"].justify-start, .justify-start > [data-testid="message_content"], [data-testid="message_content"] .flow-markdown-body',
    row: '[data-testid="message_content"]',
  },
  kimi: {
    user: '.chat-content-item-user, .segment-user, .chat-content-item .user-content',
    assistant: '.chat-content-item-assistant, .segment-assistant, .chat-content-item .markdown',
    row: '.chat-content-item',
  },
  qwen: {
    // contentBox also wraps replies and previews. It does not establish authorship.
    user: '.qwen-chat-message-user, [class*="questionItem-"]',
    assistant: '.qwen-chat-message-assistant, [class*="answerItem-"], .qk-markdown, [class*="qk-markdown-"]',
    row: '.qwen-chat-message',
  },
  yuanbao: {
    user: '.agent-chat__list__item--human, .agent-chat__list__item .agent-chat__conv--human',
    assistant: '.agent-chat__list__item--ai, .agent-chat__list__item--bot, .agent-chat__list__item--assistant',
    row: '.agent-chat__list__item',
  },
};

// Only select the main conversation cards, not search or suggestion panels.
const QWEN_ROUNDS: Adapter = {
  user: '[data-chat-question-wrap]',
  assistant: '[data-chat-answers-wrap] .answer-common-card .qk-markdown',
  row: '[data-chat-question-wrap], [data-chat-answers-wrap]',
};
// The Go workbench also renders unrelated Markdown in document previews,
// plans and timelines. Only the authored question and final answer qualify.
const QWEN_GO: Adapter = {
  user: '[class*="userBubble-"], [class*="userQueryBlock-"] [class*="userBubbleSlate-"]',
  assistant: '[class*="selectableAnswerContent-"], [class*="timelineFinalAnswer-"]',
  row: '[class*="messageRow-"]',
};
function routeAdapter(rawUrl: string, provider: string): Adapter {
  return provider === 'qwen' && QWEN_GO_PATH.test(new URL(rawUrl).pathname.replace(/\/$/, ''))
    ? QWEN_GO : SITES[provider];
}

const PENDING = [
  '[data-is-streaming="true"]', '[data-streaming="true"]', '[aria-busy="true"]',
  '[data-message-status="streaming"]', '[data-status="streaming"]', '.result-streaming',
  '.response-streaming', '.ds-typing', '.streaming-animation',
].join(',');
const STOP = [
  'button[data-testid="stop-button"]', 'button[data-testid="stop-response"]',
  'button[aria-label*="Stop generating" i]', 'button[aria-label*="Stop response" i]',
  'button[aria-label*="停止生成"]', 'button[aria-label*="停止回复"]',
].join(',');
const ID_ATTRS = ['data-message-id', 'data-message-uuid', 'data-msg-id', 'message-id'];
const WITH_METADATA = [...ID_ATTRS, 'data-created-at', 'data-create-time', 'data-timestamp']
  .map(attr => '[' + attr + ']').join(',');

function nativeId(el: Element, holder: Element | null): string | undefined {
  for (const source of [el, holder]) {
    for (const attr of ID_ATTRS) {
      const id = safeId(source?.getAttribute(attr));
      if (id) return id;
    }
  }
}

function transcriptId(el: Element): string | undefined {
  if (el.matches(CHATGPT_PROMPT)) {
    return safeId(el.closest('[data-accepted-prompt-id]')?.getAttribute('data-accepted-prompt-id'));
  }
  if (el.matches(CHATGPT_ANSWER)) return safeId(el.getAttribute('data-response-body'));
}

function timestamp(el: Element, holder: Element | null): number | undefined {
  const explicit = (source: Element | null) => source?.getAttribute('data-created-at')
    ?? source?.getAttribute('data-create-time') ?? source?.getAttribute('data-timestamp');
  // One virtual row can contain both a prompt and an answer. Restrict time
  // evidence to the individual message, never its shared turn or page.
  const scope = el.matches(CHATGPT_PROMPT) ? el.closest('[data-accepted-prompt-id]')
    : el.matches(CHATGPT_ANSWER) ? el.closest('[data-chatgpt-assistant-response][data-final-response]') : null;
  const owner = scope?.querySelectorAll('[data-user-message-bubble],[data-response-body]').length === 1 ? scope : null;
  // A date in quoted or authored content is not a message timestamp.
  const times = owner ? owner.querySelectorAll('time[datetime]')
    : el.matches('article[data-message-author-role]') ? el.querySelectorAll(':scope > time[datetime]') : [];
  const time = times.length === 1 && !excludedMessage(times[0]) && !times[0].closest('pre,code,blockquote')
    && !(scope && el.contains(times[0])) ? times[0] : null;
  const raw = explicit(el) ?? explicit(holder) ?? explicit(owner) ?? time?.getAttribute('datetime');
  if (!raw) return;
  const at = /^\d{10}$/.test(raw) ? Number(raw) * 1000
    : /^\d{13}$/.test(raw) ? Number(raw)
    : /^\d{4}-\d\d-\d\dT.+(?:Z|[+-]\d\d:\d\d)$/.test(raw) ? Date.parse(raw) : NaN;
  if (at >= 100_000_000_000 && at <= Date.now() + 300_000) return at;
}

export function readAiPage(doc: Document, rawUrl: string, mode: 'live' | 'history-window' = 'live', images = false, blockedDomains: string[] = []): AiPage | null {
  const provider = aiSite(rawUrl);
  const session = aiSession(rawUrl);
  if (!provider || !session || !doc.body || privateAiView(doc)) return null;
  if (aiSite(doc.URL) && (aiSite(doc.URL) !== provider || aiSession(doc.URL) !== session)) return null;
  const host = new URL(rawUrl).hostname;
  if (provider === 'kimi' && !activeKimiSession(doc, rawUrl)) return null;
  const layout = routeAdapter(rawUrl, provider);
  // A round contains two roles. Never scan its reasoning or a cached
  // recommendation as a standalone reply, even when no answer has loaded.
  const site = provider === 'qwen' && keyedQwenHost(host) && layout !== QWEN_GO
    && doc.querySelector('[data-chat-list-key], [data-chat-question-wrap], [data-chat-answers-wrap]')
    ? QWEN_ROUNDS : layout;
  const user = site.user + ', [data-message-role="user"], [data-message-id][data-role="user"]';
  const assistant = site.assistant + ', [data-message-role="assistant"], [data-message-id][data-role="assistant"]';
  const marker = user + ', ' + assistant;
  const opposing = (role: 'assistant' | 'user') =>
    '[data-message-author-role="' + role + '"], [data-message-role="' + role + '"], [data-message-id][data-role="' + role + '"]';
  // Some SPAs keep the previous chat mounted in a hidden sibling for back
  // navigation. During a transition, wait for a single visible page.
  const main = 'main, [role="main"]';
  const surfaces = [...doc.querySelectorAll(main)].filter(el => !el.parentElement?.closest(main));
  const visible = surfaces.filter(el => !excludedMessage(el));
  // Claude may expose a second visible main for navigation. Select only
  // the unique chat transcript whose owning column names this conversation.
  const columns = provider === 'claude-web' ? visible.filter(m =>
    m.matches('[data-testid="chat-column"][data-conv-id]')) : [];
  if (columns.length && (columns.length !== 1 || columns[0].getAttribute('data-conv-id') !== session)) return null;
  const transcripts = columns[0]?.querySelectorAll('[data-testid="transcript-list"]');
  if (transcripts && transcripts.length !== 1) return null;
  if (!transcripts && surfaces.length && visible.length !== 1) return null;
  const root = transcripts?.[0] ?? visible[0] ?? doc.body;
  const turns: AiTurn[] = [];
  const structured = messageTimes(doc);
  const ids = new Set<string>();
  const rendered = new Set<string>();
  let characters = 0;
  let lastPosition = -1;
  let previewBudget = 12 * 1024 * 1024;
  // A history reader checks pagination and the first role after joining
  // windows. A passive single view has no such evidence.
  let incomplete = mode === 'live' && Boolean(root.querySelector(
    '[data-has-more="true"], [data-virtualized="true"], [data-virtualized-turn], [data-testid="load-more-messages"]',
  ));
  if (site === QWEN_ROUNDS) {
    let expected = 0;
    for (const group of root.querySelectorAll('[data-chat-list-key]')) {
      if (excludedMessage(group)) continue;
      const index = group.getAttribute('data-chat-list-index');
      if (index !== null && index !== String(expected)) incomplete = true;
      expected++;
      // A thought panel can also contain Markdown, before any final answer.
      if (![site.user, site.assistant].every(selector =>
          [...group.querySelectorAll(selector)].some(el => !excludedMessage(el)))) incomplete = true;
    }
  }
  if (site.row) {
    for (const row of root.querySelectorAll(site.row)) {
      if (!row.closest(marker) && !row.querySelector(marker) && !excludedMessage(row)) {
        incomplete = true;
        break;
      }
    }
  }
  for (const el of root.querySelectorAll(marker)) {
    // Nested content tags (Gemini queries / model responses, Markdown wrappers)
    // should not produce a second copy of the same message.
    if (el.parentElement?.closest(marker)) continue;
    if (excludedMessage(el)) continue;
    if (provider === 'qwen' || provider === 'kimi') {
      const surface = el.closest('[data-session-switch-state]');
      if ((site === QWEN_ROUNDS || surface?.hasAttribute('data-session-id')) &&
          surface?.getAttribute('data-session-id') !== session) return null;
    }
    const author = el.matches(user);
    const conflict = provider === 'kimi'
      ? author ? '.segment-assistant,.chat-content-item-assistant' : '.segment-user,.chat-content-item-user'
      : provider === 'qwen'
        ? author ? '[class*="answerItem-"],.qwen-chat-message-assistant,[data-chat-answers-wrap]'
          : '[class*="questionItem-"],.qwen-chat-message-user,[data-chat-question-wrap]'
        : null;
    if (conflict && (el.matches(conflict) || el.querySelector(conflict))) {
      incomplete = true;
      continue;
    }
    if (author === el.matches(assistant) || el.querySelector(opposing(author ? 'assistant' : 'user'))
      || (provider === 'chatgpt' && el.querySelector(author ? CHATGPT_ANSWER : CHATGPT_PROMPT))) {
      incomplete = true;
      continue;
    }
    // Message metadata can live on a surrounding row. Never inherit a session
    // timestamp or ID from a container holding multiple messages.
    const row = site.row ? el.closest(site.row) : null;
    let position: number | undefined;
    if (provider === 'yuanbao') {
      const source = row ?? el;
      const speaker = source.getAttribute('data-conv-speaker');
      if (speaker !== null && speaker !== (author ? 'human' : 'ai')) {
        incomplete = true;
        continue;
      }
      if (source.matches('[data-conv-sensitive="true"],[data-conv-sensitive="1"]')) {
        incomplete = true;
        continue;
      }
      // During a route transition the old rows can remain mounted. This
      // composite key identifies a slot, which edits can reuse for new text.
      const conv = source.getAttribute('data-conv-id');
      const ordinal = source.getAttribute('data-conv-idx');
      if (conv !== null || ordinal !== null) {
        if (!ordinal || !/^[1-9]\d{0,7}$/.test(ordinal) || Number(ordinal) > 10_000_001
          || conv !== session + '_' + ordinal || !speaker) return null;
        position = Number(ordinal) - 1;
        if (position <= lastPosition) return null;
        if (position !== lastPosition + 1) incomplete = true;
        lastPosition = position;
      }
      if (source.matches('[data-conv-multi-answer="true"]') ||
          source.querySelector('[class*="PageTurning_page-turning"]')) incomplete = true;
    }
    const parent = el.parentElement?.closest(WITH_METADATA);
    const holder = parent && parent !== root && (parent === row || parent === el.parentElement)
      && [...parent.querySelectorAll(marker)].every(m => el.contains(m)) ? parent : null;
    const transcript = provider === 'chatgpt' && el.matches(CHATGPT_PROMPT + ', ' + CHATGPT_ANSWER);
    // Doubao puts the ID on the inner content, not the role wrapper.
    const inner = provider === 'doubao' && el.matches('[data-testid="send_message"],[data-testid="receive_message"]')
      ? [...el.querySelectorAll('[data-testid="message_content"][data-message-id]')].filter(m =>
        !excludedMessage(m) && !m.closest('blockquote,pre,code')) : [];
    const nested = inner.length === 1 ? nativeId(inner[0], null) : undefined;
    const direct = transcript ? transcriptId(el) : nativeId(el, holder);
    if (direct && nested && direct !== nested) { incomplete = true; continue; }
    const id = direct ?? nested;
    const rowKey = renderedKey(el, provider, host, author);
    if (rowKey === null) return null;
    if (rowKey) {
      // Multiple simultaneously mounted answers are not an active branch.
      const unique = (provider === 'qwen' ? (author ? 'q:' : 'a:') : '') + rowKey;
      if (rendered.has(unique)) return null;
      rendered.add(unique);
    }
    if (provider === 'kimi' && el.querySelector('.stop-tip,.stop-tip-wrapper,.segment-generate-tip')) incomplete = true;
    const parentRow = el.parentElement;
    const pair = provider === 'gemini-web' && !id && el.matches('user-query,model-response')
      && parentRow?.parentElement?.matches('infinite-scroller') && /^[0-9a-f]{16}$/i.test(parentRow.id)
      && parentRow.querySelectorAll(':scope > user-query').length === 1
      && parentRow.querySelectorAll(':scope > model-response').length === 1
      && root.querySelectorAll('[id="' + parentRow.id + '"]').length === 1 ? parentRow.id : undefined;
    // These IDs can be blank while hydrating. Falling back to a text hash
    // would create a second message when the native ID arrives.
    if (transcript && !id) {
      incomplete = true;
      continue;
    }
    if (id && ids.has(id)) {
      incomplete = true;
      continue;
    }
    // A historical reply may have an empty, permanently busy card between
    // two already rendered text blocks. Keep its prose, mark the card gap.
    const busy = mode === 'history-window' && provider === 'doubao' && !author && id
      ? [...el.querySelectorAll('[aria-busy="true"]')] : [];
    const cardGap = busy.length > 0 && busy.every(n => n.matches('.v-list-force-render') &&
      !n.textContent?.trim() && n.querySelector('[class*="loadingCard-"]')) &&
      [...el.querySelectorAll('[data-testid="message_text_content"]')].filter(n =>
        n.textContent?.trim() && !n.closest('[aria-busy="true"]')).length >= 2;
    if (cardGap) incomplete = true;
    const pending = !author && (el.matches(PENDING) || Boolean(row?.matches(PENDING)) ||
      hasVisibleStatus(el, cardGap ? PENDING.replace('[aria-busy="true"],','') : PENDING)
      || Boolean(row?.matches('[data-talvt-turn-state]:not([data-talvt-turn-state="complete"])')));
    const gemini = provider === 'gemini-web' && author;
    const body = turnBody(el, rawUrl, gemini, images && !pending, blockedDomains);
    // Keep a stable content key when previews are enabled on ID-less sites.
    if (images && body.attachments && !id && !pending) {
      const plain = turnBody(el, rawUrl, gemini);
      if (plain.text) body.text = plain.text;
    }
    if (body.images) {
      const bytes = body.images.reduce((n, p) => n + p.png.length, 0);
      if (bytes > previewBudget) delete body.images;
      else previewBudget -= bytes;
    }
    // A native, image-only turn still exists if the preview is unavailable.
    if (!body.text && (id || rowKey) && body.attachments) {
      if (el.querySelector('.attachment-list-file')) body.text = '[附件]';
      else if (el.querySelector('img')) body.text = '[图片 1]';
    }
    if (!body.text) {
      incomplete = true;
      continue;
    }
    if (mode === 'history-window') {
      characters += body.text.length;
      if (turns.length >= HISTORY_MAX_TURNS || characters > HISTORY_MAX_CHARS) throw Error('limit');
    }
    const timeKey = transcript || provider === 'doubao' ? id : rowKey;
    const renderedAt = timeKey ? structured.get((author ? 'user:' : 'assistant:') + timeKey) : undefined;
    const domAt = timestamp(el, transcript && holder === row ? null : holder);
    const timing: Partial<AiTurn> = domAt && renderedAt && Math.abs(domAt - renderedAt) > 1000
      ? {time_conflict:true} : domAt ? {at:domAt, time_source:'dom'}
        : renderedAt ? {at:renderedAt, time_source:'rendered'} : {};
    if (id) ids.add(id);
    turns.push({
      role: author ? 'user' : 'assistant', ...body,
      ...(position !== undefined && !id ? { rendered_index:position } : {}),
      ...(rowKey && !id ? {rendered_key: rowKey} : {}),
      ...(id ? { id } : {}), ...(pair ? { pair } : {}), ...timing, ...(pending ? { pending } : {}),
    });
    if ((body.attachments ?? 0) > (body.images?.length ?? 0) || body.truncated || pending) incomplete = true;
  }
  if (!turns.length) return null;
  // Never mix absolute row numbers and offsets within a partial render.
  if (turns.some(t => t.rendered_index !== undefined) && turns.some(t => t.rendered_index === undefined)) return null;
  const last = turns.at(-1)!;
  if (last.role === 'assistant' && hasVisibleStatus(doc, STOP)) {
    last.pending = true;
    incomplete = true;
  }
  if (mode === 'live' && turns[0].role !== 'user') incomplete = true;
  return { provider, session, title: limitText(redactInlineSecrets(doc.title || '').trim(), 240), turns, incomplete };
}
