/** These page keys survive a reload, but do not establish export IDs or times. */
const KIMI_KEY = /^(?:[a-z\d]{20}|[a-f\d]{8}(?:-[a-f\d]{4}){3}-[a-f\d]{12})$/i;
const QWEN_KEY = /^[a-f\d]{32}-[a-z\d]{8}$/i;
export function keyedQwenHost(host: string) {
  return host === 'www.qianwen.com' || host === 'qianwen.com' || host === 'tongyi.aliyun.com';
}

export function validRenderedKey(provider: string, host: string, key: unknown): key is string {
  if (typeof key !== 'string') return false;
  return provider === 'kimi' ? KIMI_KEY.test(key)
    : provider === 'qwen' && keyedQwenHost(host) && QWEN_KEY.test(key);
}

export function activeKimiSession(doc: Document, rawUrl: string): boolean {
  const links = doc.querySelectorAll('.next-sidebar-history-item.is-active .next-sidebar-history-item__link');
  if (!links.length) return true;
  const href = links[0].getAttribute('href');
  if (links.length !== 1 || !href) return false;
  try {
    const url = new URL(rawUrl), link = new URL(href, url);
    return url.origin === link.origin && link.pathname.replace(/\/$/, '') === url.pathname.replace(/\/$/, '');
  } catch { return false; }
}

// undefined means an older, unkeyed layout. null means inconsistent evidence:
// wait for the route or a partially mounted row to settle.
export function renderedKey(el: Element, provider: string, host: string, user: boolean) {
  if (provider === 'kimi') {
    const item = el.closest('.chat-content-item');
    if (!item?.matches('[data-archer-id],[data-conversation-turn-id]')) return;
    const key = item.getAttribute('data-archer-id');
    const prompt = item.getAttribute('data-conversation-turn-id');
    if (!validRenderedKey(provider, host, key) || (prompt !== null && (!user || prompt !== key))) return null;
    return key;
  }
  if (provider !== 'qwen' || !keyedQwenHost(host)) return;
  const item = el.closest('[data-chat-list-key]');
  const wrap = el.closest('[data-chat-question-wrap],[data-chat-answers-wrap]');
  if (!item && !wrap) return;
  const key = item?.getAttribute('data-chat-list-key');
  const round = el.closest('.chat-round[data-chat]');
  if (!validRenderedKey(provider, host, key) || !item?.contains(round) ||
      round?.getAttribute('data-chat') !== key || !round.contains(wrap) ||
      wrap?.getAttribute(user ? 'data-chat-question-wrap' : 'data-chat-answers-wrap') !== key) return null;
  return key;
}
