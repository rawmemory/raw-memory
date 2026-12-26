/**
 * URL privacy sanitizer & sensitive-domain blocklist.
 * Normalize page references for the Hub and strip sensitive fields before
 * anything is sent to the worker or stored in the offline queue.
 */

import type { ActiveTabReport } from './types';

const STRIP_PARAM_EXACT = new Set([
  'fbclid',
  'gclid',
  'dclid',
  'msclkid',
  'mc_cid',
  'mc_eid',
  'yclid',
  'spm',
  'spm_id_from',
  'vd_source',
  'from',
  'isappinstalled',
  'share_source',
  'ref',
  'ref_src',
  'ref_url',
  'token',
  'access_token',
  'refresh_token',
  'id_token',
  'auth',
  'auth_token',
  'oauth_token',
  'private_token',
  'client_secret',
  'authorization',
  'bearer',
  'jwt',
  'csrf_token',
  'xsrf_token',
  'nonce',
  'ticket',
  'code',
  'state',
  'session',
  'session_id',
  'sid',
  'jsessionid',
  'phpsessid',
  'sig',
  'signature',
  'key',
  'api_key',
  'apikey',
  'secret',
  'password',
  'passwd',
  'pwd',
  'x-amz-signature',
  'x-amz-credential',
  'x-amz-security-token',
  'x-goog-signature',
  'x-goog-credential',
]);

const SENSITIVE_PARAM_PATTERN =
  /^(?:x-amz-|x-goog-|oauth_)|(?:^|[_-])(?:token|secret|password|passwd|apikey|api_key|signature|credential|auth_key|access_key|private_key)$/i;

const AI_CHAT_DEFAULT_BLOCKED_DOMAINS = [
  // A general reading permission does not include AI conversation histories.
  // These sites require independent consent and are excluded from page capture.
  'chatgpt.com', 'chat.openai.com', 'claude.ai', 'gemini.google.com',
  'chat.deepseek.com', 'doubao.com', 'kimi.com', 'kimi.moonshot.cn',
  'qianwen.com', 'tongyi.aliyun.com', 'chat.qwen.ai', 'yuanbao.tencent.com',
];

const SENSITIVE_DEFAULT_BLOCKED_DOMAINS = [
  'localhost',
  '127.0.0.1',
  '::1',
  'accounts.google.com',
  'login.microsoftonline.com',
  'login.live.com',
  'appleid.apple.com',
  'idmsa.apple.com',
  '1password.com',
  'bitwarden.com',
  'vault.bitwarden.com',
  'lastpass.com',
  'dashlane.com',
  'keepersecurity.com',
  'pass.proton.me',
  'paypal.com',
  'alipay.com',
  'tenpay.com',
  'chase.com',
  'bankofamerica.com',
  'icbc.com.cn',
  'cmbchina.com',
  'ccb.com',
  'abchina.com',
  'boc.cn',
];

const DEFAULT_BLOCKED_DOMAINS = [
  ...AI_CHAT_DEFAULT_BLOCKED_DOMAINS,
  ...SENSITIVE_DEFAULT_BLOCKED_DOMAINS,
];

const SECRET_RE =
  /(?:sk-(?:proj-|svcacct-|admin-|live-|test-|ant-)?[A-Za-z0-9_-]{20,}|(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{20,}|(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{25,}|github_pat_[A-Za-z0-9_]{25,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,}|lin_api_[A-Za-z0-9]{24,}|sbp_[A-Za-z0-9_-]{24,}|sb_secret_[A-Za-z0-9_-]{20,}|gsk_[A-Za-z0-9]{24,}|hf_[A-Za-z0-9]{24,}|pplx-[A-Za-z0-9]{24,}|xai-[A-Za-z0-9]{24,}|xox[baprs]-[A-Za-z0-9-]{20,}|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})/g;

const SECRET_TEST_RE = new RegExp(SECRET_RE.source);
// Also cover opaque tokens without a known provider prefix when the text
// identifies them explicitly (headers, JSON and configuration examples).
const SECRET_FIELD_RE =
  /\b(?:authorization\s*:\s*(?:bearer|basic)\s+[^\s,;]+|(?:api[-_]?key|client[-_]?secret|(?:access|refresh|auth)[-_]?token|password|passwd)["']?\s*[:=]\s*(?:"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|[^\s,;)&]+))/gi;
const SECRET_FIELD_TEST_RE = new RegExp(SECRET_FIELD_RE.source, 'i');

export function containsInlineSecret(text: string): boolean {
  return Boolean(text && (SECRET_TEST_RE.test(text) || SECRET_FIELD_TEST_RE.test(text)));
}

// Check the decoded value as well as the original. Do not turn an escaped
// delimiter into a real URL separator when saving the non-sensitive path.
function decodedPart(value: string): string {
  try {
    return decodeURIComponent(value);
  } catch {
    return value;
  }
}

const CREDENTIAL_COMPONENT =
  /^(?:(?:(?:access|refresh|private|id|auth)[-_]?)?token|api[-_]?key|(?:client[-_]?)?secret|signature|(?:reset[-_]?)?password|password[-_]?reset|passwd)$/i;
const CREDENTIAL_ASSIGNMENT =
  /(?:^|[?#&;/])(?:[\w-]*token|api[-_]?key|password|passwd|(?:client[-_]?)?secret|signature|auth|session(?:[-_]?id)?)=/i;

export function isSensitiveQueryParam(key: string, value: string): boolean {
  const decodedKey = decodedPart(key).trim().replace(/^(?:amp;)+/i, '');
  const variants = [decodedKey.toLowerCase(), decodedKey.replace(/([a-z])([A-Z])/g, '$1_$2').toLowerCase()];
  if (variants.some(k => k.startsWith('utm_') || STRIP_PARAM_EXACT.has(k) || SENSITIVE_PARAM_PATTERN.test(k))) return true;
  const decoded = decodedPart(value);
  return CREDENTIAL_COMPONENT.test(decodedKey) || SECRET_TEST_RE.test(decodedKey) ||
    SECRET_TEST_RE.test(decoded) || CREDENTIAL_ASSIGNMENT.test(decoded) || /:\/\/[^/\s]+@/.test(decoded)
    || safePathname(decoded) !== decoded;
}

function safePathname(pathname: string): string {
  let privateNext = false;
  return pathname.split('/').map((segment) => {
    if (!segment) return '';
    const decoded = decodedPart(decodedPart(segment));
    const parts = decoded.split('/');
    const privateSegment = privateNext || SECRET_TEST_RE.test(decoded) || CREDENTIAL_ASSIGNMENT.test(decoded)
      || parts.slice(0, -1).some(part => CREDENTIAL_COMPONENT.test(part));
    privateNext = CREDENTIAL_COMPONENT.test(parts.at(-1)!);
    return privateSegment ? '[REDACTED]' : segment;
  }).join('/');
}

/** Preserve the actual origin and route for links in the article. */
export function sanitizeArticleUrl(input: URL): string {
  const result = new URL(input.href);
  result.username = '';
  result.password = '';
  result.pathname = safePathname(result.pathname);
  for (const [key, value] of input.searchParams) {
    if (isSensitiveQueryParam(key, value)) result.searchParams.delete(key);
  }
  const anchor = decodedPart(result.hash.slice(1));
  if (/[?=&]/.test(anchor) || SECRET_TEST_RE.test(anchor) || safePathname(anchor) !== anchor) {
    result.hash = '';
  }
  return result.href;
}

export function extractDomain(rawUrl: string): string {
  try {
    const host = new URL(rawUrl).hostname.toLowerCase();
    return host.startsWith('www.') ? host.slice(4) : host;
  } catch {
    return '';
  }
}

export function canonicalizeUrl(rawUrl: string): string {
  const parsed = new URL(rawUrl.trim());
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    return rawUrl.trim();
  }
  let host = parsed.hostname.toLowerCase();
  if (host.startsWith('www.')) {
    host = host.slice(4);
  }
  const kept: Array<[string, string]> = [];
  for (const [k, v] of parsed.searchParams.entries()) {
    if (!v || isSensitiveQueryParam(k, v)) {
      continue;
    }
    kept.push([k, v]);
  }
  kept.sort((a, b) => (a[0] === b[0] ? a[1].localeCompare(b[1]) : a[0].localeCompare(b[0])));
  const search = new URLSearchParams(kept).toString();
  let pathname = safePathname(parsed.pathname || '/').replace(/\/{2,}/g, '/');
  if (pathname.length > 1 && pathname.endsWith('/')) {
    pathname = pathname.slice(0, -1);
  }
  const port = parsed.port && parsed.port !== '80' && parsed.port !== '443' ? `:${parsed.port}` : '';
  return `https://${host}${port}${pathname}${search ? `?${search}` : ''}`;
}

function isNonGlobalIpHost(rawHost: string): boolean {
  const host = rawHost.toLowerCase().replace(/^\[|\]$/g, '').split('%')[0];
  if (!host) return true;
  const ipv4Match = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(host);
  if (ipv4Match) {
    const [a, b] = [Number(ipv4Match[1]), Number(ipv4Match[2])];
    if (a === 0 || a === 10 || a === 127) return true;
    if (a === 169 && b === 254) return true;
    if (a === 172 && b >= 16 && b <= 31) return true;
    if (a === 192 && b === 168) return true;
    if (a === 100 && b >= 64 && b <= 127) return true;
    if (a >= 224) return true;
    return false;
  }
  if (host.includes(':')) {
    // WHATWG URLs serialize loopback, IPv4-compatible and IPv4-mapped
    // literals as compressed hexadecimal groups.
    if (host.startsWith('::')) return true;
    if (/^(?:fc|fd)[0-9a-f]{2}:/.test(host)) return true; // Unique local fc00::/7
    if (/^fe[89ab][0-9a-f]:/.test(host)) return true; // Link-local fe80::/10
    if (/^ff[0-9a-f]{2}:/.test(host)) return true; // Multicast
  }
  return false;
}

function matchesBlockedDomain(rawUrl: string, defaults: readonly string[], userBlocked: string[] = []): boolean {
  let parsed: URL;
  try {
    parsed = new URL(rawUrl);
  } catch {
    return true;
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    return true;
  }
  const host = parsed.hostname.toLowerCase().replace(/^\[|\]$/g, '').replace(/\.+$/, '');
  if (!host || host.endsWith('.local') || isNonGlobalIpHost(host)) {
    return true;
  }
  if (/(?:^|\.)(?:bank|ebank|onlinebanking|sso|oauth|auth|signin|login)\./.test(host)) {
    return true;
  }
  const combined = [...defaults, ...userBlocked.map((d) => d.trim().toLowerCase())];
  for (const rule of combined) {
    if (!rule) continue;
    const cleanRule = rule.replace(/^\[|\]$/g, '').replace(/\.+$/, '');
    if (host === cleanRule || host.endsWith(`.${cleanRule}`)) {
      return true;
    }
  }
  return false;
}

export function isDomainBlocked(rawUrl: string, userBlocked: string[] = []): boolean {
  return matchesBlockedDomain(rawUrl, DEFAULT_BLOCKED_DOMAINS, userBlocked);
}

/** Policy check for explicitly opted-in AI-chat capture: preserves all local,
 * auth, banking, password-manager and user block rules without treating the
 * generic-reader AI exclusion list as a user opt-out. */
export function isAiDomainBlocked(rawUrl: string, userBlocked: string[] = []): boolean {
  return matchesBlockedDomain(rawUrl, SENSITIVE_DEFAULT_BLOCKED_DOMAINS, userBlocked);
}

export function redactInlineSecrets(text: string): string {
  // Markdown supplied by a site or third-party reader can bypass DOM link
  // conversion. Keep safe URLs byte-for-byte, including punctuation.
  const cleaned = text.replace(/https?:\/\/[^\s<>"'\x60)]+/gi, (raw) => {
    try {
      const url = new URL(raw);
      const safe = sanitizeArticleUrl(url);
      return safe === url.href ? raw : safe;
    } catch {
      return '[REDACTED_URL]';
    }
  });
  // Relative Markdown links can also carry credentials. Avoid inventing a
  // base URL in saved text when a relative destination needs redaction.
  return cleaned.replace(/(\]\(\s*<?)([^\s<>"'\x60)]+)/g, (match, prefix, href) => {
    if (/^https?:\/\//i.test(href)) return match;
    try {
      const url = new URL(href, 'https://relative.invalid/');
      if (url.protocol === 'https:' && sanitizeArticleUrl(url) === url.href) return match;
    } catch {
      // Invalid destination.
    }
    return prefix + '[REDACTED_URL]';
  })
    .replace(/-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)/g, '[REDACTED_SECRET]')
    .replace(SECRET_FIELD_RE, '[REDACTED_SECRET]')
    .replace(SECRET_RE, '[REDACTED_SECRET]');
}

/**
 * Build a strictly sanitized Active Tab payload for `/api/v2/browser/active-tab` (REC-262).
 * Strips ALL query strings, fragments, userinfo, and inline secrets in paths/titles, and
 * drops blocked/sensitive/localhost/non-HTTP(S) URLs fail-closed.
 */
export function sanitizeActiveTabPayload(
  params: {
    url: string;
    title?: string;
    observedAtMs?: number;
  },
  userBlocked: string[] = [],
): ActiveTabReport | null {
  const rawUrl = String(params.url || '').trim();
  if (!rawUrl || isDomainBlocked(rawUrl, userBlocked)) {
    return null;
  }
  let parsed: URL;
  try {
    parsed = new URL(rawUrl);
  } catch {
    return null;
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    return null;
  }
  const host = parsed.hostname.toLowerCase();
  if (!host) {
    return null;
  }
  const port =
    parsed.port &&
    !((parsed.protocol === 'https:' && parsed.port === '443') || (parsed.protocol === 'http:' && parsed.port === '80'))
      ? `:${parsed.port}`
      : '';
  const origin = `${parsed.protocol}//${host}${port}`;
  const safeSegments = safePathname(parsed.pathname || '/').split('/').filter(Boolean);
  const safePath = safeSegments.length > 0 ? `/${safeSegments.join('/')}` : '/';
  const cleanTitle = redactInlineSecrets(String(params.title || '').trim()).slice(0, 200);
  const observedAtMs =
    typeof params.observedAtMs === 'number' && Number.isFinite(params.observedAtMs) && params.observedAtMs > 0
      ? Math.round(params.observedAtMs)
      : Date.now();
  return {
    origin,
    url: `${origin}${safePath}`,
    title: cleanTitle,
    observed_at_ms: observedAtMs,
  };
}

export function stableShortHash(input: string): string {
  // Deterministic 64-bit FNV-1a hex digest (browser-safe without subtleCrypto async overhead)
  let h1 = 0x811c9dc5;
  let h2 = 0x01000193;
  for (let i = 0; i < input.length; i++) {
    const ch = input.charCodeAt(i);
    h1 = Math.imul(h1 ^ ch, 0x01000193);
    h2 = Math.imul(h2 ^ (ch + i), 0x85ebca6b);
  }
  return `${(h1 >>> 0).toString(16).padStart(8, '0')}${(h2 >>> 0).toString(16).padStart(8, '0')}`;
}
