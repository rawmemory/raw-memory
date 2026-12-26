// Shared by the popup, worker and page. Keep article extraction and DOM readers
// out of the worker and popup bundles, including indirect imports.
import { containsInlineSecret, isAiDomainBlocked } from './sanitizer';
import type { ExtensionSettings } from './types';

export const HISTORY_MAX_TURNS = 8000;
export const HISTORY_MAX_CHARS = 8_000_000;

export const AI_HOSTS: Record<string, string[]> = {
  chatgpt: ['chatgpt.com', 'chat.openai.com'],
  'claude-web': ['claude.ai'],
  'gemini-web': ['gemini.google.com'],
  'deepseek-web': ['chat.deepseek.com'],
  doubao: ['www.doubao.com', 'doubao.com'],
  kimi: ['www.kimi.com', 'kimi.com', 'kimi.moonshot.cn'],
  qwen: ['www.qianwen.com', 'qianwen.com', 'tongyi.aliyun.com', 'chat.qwen.ai'],
  yuanbao: ['yuanbao.tencent.com'],
};

const PROVIDER = new Map(Object.entries(AI_HOSTS).flatMap(([provider, hosts]) =>
  hosts.map(host => [host, provider] as const)));

/** Identify even excluded chat routes so generic reading does not capture them. */
export function aiSite(rawUrl: string): string | null {
  try {
    return PROVIDER.get(new URL(rawUrl).hostname.replace(/\.$/, '')) ?? null;
  } catch {
    return null;
  }
}

const RESERVED = /^(?:new|new_chat|history|login|settings|search|project|home|workbench|share|shared|public|temp|temporary|incognito|anonymous|private|guest|discover|start|undefined|null)$/i;
export const QWEN_GO_PATH = /^\/(?:qianwen\/)?chat\/workbench(?:\/([^/]+))?$/;
const QWEN_TOOL = /^(?:agents|my-space|favorites|phoneTask|file-preview|document-translation)$/i;
export function safeId(raw: string | null | undefined): string | undefined {
  return raw && /^[A-Za-z0-9_-]{1,160}$/.test(raw) && !containsInlineSecret(raw) ? raw : undefined;
}

function threadId(url: URL, provider: string): string | undefined {
  const path = url.pathname.replace(/\/$/, '');
  switch (provider) {
    case 'chatgpt':
      return path.match(/^\/(?:g\/g-[^/]+\/)?c\/([^/]+)$/)?.[1];
    case 'claude-web':
      // Cloud sessions have a separate namespace from /code settings,
      // the repository picker and the session list.
      return path.match(/^\/chat\/([^/]+)$/)?.[1]
        ?? path.match(/^\/code\/((?:session|cse)_[A-Za-z0-9][\w-]*)$/)?.[1];
    case 'gemini-web': {
      // A Gem is reused across conversations. Its own ID and "gem" are
      // never thread IDs, even before the first prompt changes the route.
      const route = path.replace(/^\/u\/\d+\//, '/');
      const gem = route.match(/^\/(?:app\/)?gem\/([\w-]+)\/([^/]+)$/);
      if (gem) return safeId(gem[1]) && !RESERVED.test(gem[1]) ? gem[2] : undefined;
      if (route !== '/app/gem') return route.match(/^\/app\/([^/]+)$/)?.[1];
      return;
    }
    case 'deepseek-web':
      return path.match(/^\/a\/chat\/s\/([^/]+)$/)?.[1];
    case 'doubao':
    case 'kimi':
      return path.match(/^\/chat\/([^/]+)$/)?.[1];
    case 'qwen': {
      if (url.hostname === 'chat.qwen.ai') return path.match(/^\/c\/([^/]+)$/)?.[1];
      // Qianwen Go can keep an old page mounted while navigating. Never
      // assign it to the landing page, tool routes or conflicting IDs.
      const work = path.match(QWEN_GO_PATH);
      const id = work ? work[1] : path.match(/^\/(?:chat|quarkchat)\/([^/]+)$/)?.[1];
      if (id && QWEN_TOOL.test(id)) return;
      const ids = [...url.searchParams].filter(([k]) => /^(?:session|conversation)_?id$/i.test(k));
      if (ids.length > 1 || (id && ids.length && ids[0][1] !== id)) return;
      return id ?? (work ? ids[0]?.[1] : undefined);
    }
    case 'yuanbao':
      // The first segment is an agent ID, not the thread itself.
      return path.match(/^\/chat\/[\w-]+\/([^/]+)$/)?.[1];
  }
}

export function aiSession(rawUrl: string): string | null {
  const provider = aiSite(rawUrl);
  if (!provider) return null;
  const url = new URL(rawUrl);
  if (url.protocol !== 'https:' || url.port || url.username || url.password || !PROVIDER.has(url.hostname)) return null;
  let fragment: string;
  try { fragment = decodeURIComponent(url.hash); } catch { return null; }
  if (/(?:^|[/?&#=])(?:share[d]?(?:[-_]?(?:id|view))?|temp(?:orary)?(?:[-_]?chat)?|incognito|private|anonymous)(?:$|[/?&#=])/i.test(
    url.pathname + fragment,
  )) return null;
  for (const [key, value] of url.searchParams) {
    if (/(?:temporary|incognito|private|share|anonymous|^temp)/i.test(key) && !/^(?:false|0)$/i.test(value)) return null;
    if (/^(?:mode|type)$/i.test(key) && /^(?:temp(?:orary)?(?:[-_]?chat)?|incognito|private|share[d]?|anonymous)$/i.test(value)) return null;
  }
  const id = safeId(threadId(url, provider));
  return id && !RESERVED.test(id) ? id : null;
}

export function siteEnabled(url: string, settings?: ExtensionSettings | null) {
  const provider = aiSite(url);
  return !!(settings?.enabled && provider && settings.aiSites?.includes(provider)
    && !isAiDomainBlocked(url, settings.blockedDomains));
}

const PRIVATE_VIEW = [
  '[data-temporary-chat="true"]', '[data-incognito="true"]', '[data-share-view="true"]',
  '[data-testid="temporary-chat-banner"]', '[data-testid="temporary-chat-toggle"][aria-pressed="true"]',
].join(',');
export function privateAiView(doc: Document): boolean {
  return !!doc.querySelector(PRIVATE_VIEW);
}
