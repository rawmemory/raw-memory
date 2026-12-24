import { containsInlineSecret, isDomainBlocked, isSensitiveQueryParam } from './sanitizer';

// Deliberately narrower than ordinary page reading. Unknown surfaces are not
// permission to index a mailbox, login flow, internal dashboard, or chat.
const PRIVATE_ROUTE = /(?:^|[./_?&#=:-])(?:accounts?|auth|oauth2?|sign[-_]?in|log[-_]?in|logout|signup|register|reset|passwords?|settings|admin|billing|payments?|checkout|wallet|bank|orders?|private|inbox|mail|webmail|messages?|messaging|chat|chats|dm|direct|compose|edit|drafts?|notifications?|sessions?|invite|token|secrets?|vault|私信|聊天|消息|登录|支付)(?=[./_?&#=:-]|$)/i;

export function eligibleObjectUrl(raw: string): boolean {
  if (raw.length > 4096 || isDomainBlocked(raw)) return false;
  try {
    const u = new URL(raw);
    if (u.protocol !== 'https:' || u.username || u.password || !u.hostname.includes('.') ||
        u.port || /[?=&]/.test(u.hash) || u.hash.startsWith('#/') || u.hash.startsWith('#!')) return false;
    const path = decodeURIComponent(u.pathname + u.hash.replace('#', '/'));
    if (/\.(?:m3u8|mpd|mp4|m4a|mp3|ogg|wav|webm|mov|flac)$/i.test(path) ||
        PRIVATE_ROUTE.test(u.hostname + path) || /[%@\\]|[a-z0-9_-]{48,}/i.test(path) ||
        containsInlineSecret(path)) return false;
    for (const [key, value] of u.searchParams) {
      if (PRIVATE_ROUTE.test(key) || PRIVATE_ROUTE.test(value) || /%[0-9a-f]{2}/i.test(key + value)) return false;
      if (!/^(utm_\w+|ref|source)$/i.test(key) && isSensitiveQueryParam(key, value)) return false;
    }
    return true;
  } catch { return false; }
}
