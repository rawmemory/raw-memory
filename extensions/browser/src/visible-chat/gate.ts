import { parseSettings } from '../types';
import { fileRoute } from './routes';

export const READ = 'READ_VISIBLE_CHAT_ONCE';
export const SETTINGS = 'context_hub_settings_v1';

export function permits(raw: string, value: unknown): boolean {
  const config = parseSettings(value);
  return !!config?.enabled && fileRoute(raw, config.blockedDomains);
}

export async function allowed(raw: string): Promise<boolean> {
  return permits(raw, (await chrome.storage.local.get(SETTINGS))[SETTINGS]);
}

export interface Target {
  id: number;
  url: string;
  windowId: number;
}

export function same(a: Target, b: Target): boolean {
  return a.id === b.id && a.windowId === b.windowId && a.url === b.url;
}

export async function current(): Promise<Target | null> {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab?.active || tab.incognito !== false || tab.pendingUrl || tab.status !== 'complete'
    || tab.id === undefined || tab.id < 0 || !tab.url || !await allowed(tab.url)) return null;
  return { id: tab.id, windowId: tab.windowId, url: tab.url };
}

export function fromPopup(msg: unknown, sender: chrome.runtime.MessageSender): msg is { type: string; url: string } {
  if (sender.id !== chrome.runtime.id || sender.tab || (sender.frameId ?? 0) !== 0
      || sender.url !== chrome.runtime.getURL('popup.html')) return false;
  const data = msg as Record<string, unknown> | null;
  return data?.type === READ && typeof data.url === 'string' && fileRoute(data.url, []);
}
