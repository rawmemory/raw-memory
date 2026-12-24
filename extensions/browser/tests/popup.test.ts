import { afterEach, expect, it, vi } from 'vitest';
import { DEFAULT_SETTINGS, type ExtensionSettings, type PageLiveStatus } from '../src/types';

// The extension's tsconfig intentionally has no Node globals.
const { readFileSync } = await vi.importActual<{
  readFileSync(path: string, encoding: 'utf8'): string;
}>('node:fs');
const html = readFileSync('popup.html', 'utf8');
const el = (id: string) => document.getElementById(id)!;
const settle = () => new Promise<void>(resolve => setTimeout(resolve, 0));

async function mount(options: {
  url?: string;
  incognito?: boolean;
  page?: Partial<PageLiveStatus> | null;
  settings?: Partial<ExtensionSettings>;
} = {}) {
  const tab = { id: 7, url: options.url ?? 'https://reading.example/article', incognito: !!options.incognito };
  const settings = { ...DEFAULT_SETTINGS, ...options.settings };
  const page = options.page === null ? null : {
    url: tab.url, domain: 'reading.example', captured: true, dwellMs: 35_000,
    blocked: false, hasSelection: false, scrollable: true, scrollDepth: 0.5,
    excerptCount: 0, relatedCount: 0, contentSource: 'dom', ...options.page,
  } satisfies PageLiveStatus;
  const runtime = vi.fn(async (msg: { type: string; patch?: Partial<ExtensionSettings> }) => {
    switch (msg.type) {
      case 'GET_STATUS':
        return { online: true, activeHubUrl: settings.hubUrl, queuedCount: 0, lostCount: 0, settings: { ...settings } };
      case 'SAVE_CONFIG':
        Object.assign(settings, msg.patch);
        return { settings: { ...settings } };
      case 'VAULT_PAIR_STATUS': return { online: true, paired: false, pending: false };
      case 'REVOKE_EVENT': return { ok: true };
      default: return { ok: false };
    }
  });
  const send = vi.fn(async (_tabId: number, msg: { type: string }) => {
    if (msg.type === 'GET_PAGE_STATUS') return page;
    if (msg.type === 'CLIP_SELECTION') return { ok: true, sourceId: 'fixture-clip' };
    if (msg.type === 'CAPTURE_NOW') return { ok: true, spooled: false };
    return { ok: false };
  });
  const create = vi.fn(async () => ({}));
  vi.stubGlobal('chrome', { runtime: { sendMessage: runtime }, tabs: {
    query: async () => [tab], sendMessage: send, create,
  } });
  // A fresh document per popup also isolates the module's DOMContentLoaded listener.
  vi.stubGlobal('document', new DOMParser().parseFromString(html, 'text/html'));
  await import('../src/popup');
  document.dispatchEvent(new Event('DOMContentLoaded'));
  await settle();
  return { runtime, send, create };
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.resetModules();
});

it('opens on the current page and links directly to browser records', async () => {
  const { create } = await mount();
  expect(el('overview').hidden).toBe(false);
  expect(el('settingsView').hidden).toBe(true);
  expect(el('pageMeta').textContent).toContain('已保存');
  expect(el('selectionClipBox').hidden).toBe(true);
  el('openBtn').click();
  await settle();
  expect(create).toHaveBeenCalledWith(expect.objectContaining({ url: 'http://127.0.0.1:8765/#channels/browser' }));
});

it('keeps a queued snapshot distinct from an acknowledged save even when the Hub is back online', async () => {
  await mount({ page: { spooled: true } });
  expect(el('pageMeta').textContent).toContain('待补传');
  expect(el('pageMeta').textContent).not.toContain('已保存');
});

it.each([
  { name: 'incognito', options: { incognito: true } },
  { name: 'internal', options: { url: 'chrome://extensions/' } },
  { name: 'unreachable', options: { page: null } },
  { name: 'blocked', options: { page: { blocked: true, hasSelection: true } } },
  { name: 'disabled', options: { settings: { enabled: false } } },
])('does not offer capture or claim success on an $name page', async ({ name, options }) => {
  const { send } = await mount(options);
  if (name === 'incognito' || name === 'internal') expect(send).not.toHaveBeenCalled();
  if (name === 'disabled') expect(el('pageMeta').textContent).toMatch(/暂停|已关闭/);
  expect(el('pageMeta').textContent).not.toContain('已保存');
  expect(el('captureBtn').matches(':disabled, [hidden], [hidden] *')).toBe(true);
  expect(el('selectionClipBox').hidden).toBe(true);
});

it('defers Vault status until expanded and returns from settings', async () => {
  const { runtime } = await mount();
  el('settingsBtn').click();
  const status = expect.objectContaining({ type: 'VAULT_PAIR_STATUS' });
  expect(el('settingsView').hidden).toBe(false);
  expect(el('overview').hidden).toBe(true);
  expect(runtime).not.toHaveBeenCalledWith(status);
  el('vaultSection').querySelector('summary')!.click();
  await vi.waitFor(() => expect(runtime).toHaveBeenCalledWith(status));
  el('backBtn').click();
  expect(el('settingsView').hidden).toBe(true);
  expect(el('overview').hidden).toBe(false);
});

it('saves just the edited switch without resubmitting hidden credentials', async () => {
  const { runtime } = await mount({ settings: { ownerToken: 'fixture-owner', vaultExtensionToken: 'fixture-vault' } });
  el('settingsBtn').click();
  el('trackLinks').click();
  el('saveBtn').click();
  await settle();
  expect(runtime.mock.calls.filter(([msg]) => msg.type === 'SAVE_CONFIG')).toEqual([
    [{ type: 'SAVE_CONFIG', patch: { trackLinks: false } }],
  ]);
});

it('keeps a selection inert and revokes only its explicit clip', async () => {
  const { runtime, send } = await mount({ page: { hasSelection: true, selectionPreview: '<b id="markup">text</b>' } });
  expect(el('selectionClipBox').hidden).toBe(false);
  expect(document.getElementById('markup')).toBeNull();
  el('clipSelectionBtn').click();
  await settle();
  expect(send).toHaveBeenCalledWith(7, expect.objectContaining({ type: 'CLIP_SELECTION', pageUrl: 'https://reading.example/article' }));
  expect(el('undoClipBtn').hidden).toBe(false);
  el('undoClipBtn').click();
  await settle();
  expect(runtime).toHaveBeenCalledWith(expect.objectContaining({ type: 'REVOKE_EVENT', sourceId: 'fixture-clip', clipTabId: 7 }));
});

it('marks an already saved page only on explicit request and sends the note', async () => {
  const { send } = await mount();
  const pin = expect.objectContaining({ type: 'CAPTURE_NOW' });
  expect(send).not.toHaveBeenCalledWith(7, pin);
  el('noteBtn').click();
  expect(el('noteBox').hidden).toBe(false);
  (el('pinNote') as HTMLInputElement).value = 'sample note';
  el('captureBtn').click();
  await settle();
  expect(send).toHaveBeenCalledWith(7, expect.objectContaining({
    type: 'CAPTURE_NOW', note: 'sample note', pageUrl: 'https://reading.example/article',
  }));
});

it('does not present a rejected domain pause as successful', async () => {
  const { runtime } = await mount();
  const label = el('blockLabel').textContent;
  el('blockDomainBtn').click();
  await settle();
  expect(runtime).toHaveBeenCalledWith(expect.objectContaining({
    type: 'BLOCK_DOMAIN', domain: 'reading.example', unblock: false,
  }));
  expect(el('blockLabel').textContent).toBe(label);
  expect(el('feedback').textContent).not.toMatch(/已暂停|已屏蔽/);
});

it.each([
  { url: 'https://login.example.org/', settings: {} },
  { url: 'https://news.example.org/', settings: { blockedDomains: ['example.org'] } },
])('respects built-in and parent site restrictions on $url', async opts => {
  const { send } = await mount(opts);
  expect(el('blockDomainBtn').hidden).toBe(true);
  expect(el('captureBtn').hidden).toBe(true);
  expect(send).not.toHaveBeenCalled();
});

it('shows the scope of a user pause and lets the same site resume', async () => {
  const { send, runtime } = await mount({ settings: { blockedDomains: ['reading.example'] } });
  expect(el('pageMeta').textContent).toContain('桌面历史同步不受影响');
  expect(el('blockLabel').textContent).toContain('恢复');
  expect(send).not.toHaveBeenCalled();
  el('blockDomainBtn').click();
  await settle();
  expect(runtime).toHaveBeenCalledWith(expect.objectContaining({
    type: 'BLOCK_DOMAIN', domain: 'reading.example', unblock: true,
  }));
});

it('discards a cancelled note and prevents duplicate marks during this popup', async () => {
  const { send } = await mount();
  el('noteBtn').click();
  (el('pinNote') as HTMLInputElement).value = 'discarded';
  el('noteBtn').click();
  el('captureBtn').click();
  el('captureBtn').click();
  await settle();
  const pins = send.mock.calls.filter(([, message]) => message.type === 'CAPTURE_NOW');
  expect(pins).toHaveLength(1);
  expect(pins[0][1]).toMatchObject({note: ''});
  expect((el('captureBtn') as HTMLButtonElement).disabled).toBe(true);
  expect(el('receipt').hidden).toBe(true);
});

it('returns to the overview without saving a draft when going back', async () => {
  const { runtime } = await mount({ settings: { ownerToken: 'stored' } });
  el('settingsBtn').click();
  expect((el('ownerToken') as HTMLInputElement).value).toBe('');
  el('trackReading').click();
  el('backBtn').click();
  el('settingsBtn').click();
  expect((el('trackReading') as HTMLInputElement).checked).toBe(true);
  expect(runtime).not.toHaveBeenCalledWith(expect.objectContaining({type: 'SAVE_CONFIG'}));
});

it('offers generic observation independently of bundled site profiles and saves only that switch', async () => {
  const { runtime } = await mount();
  el('settingsBtn').click();
  expect(el('trackObjects').closest('[hidden]')).toBeNull();
  expect((el('trackObjects') as HTMLInputElement).checked).toBe(false);
  el('trackObjects').click();
  el('saveBtn').click();
  await settle();
  expect(runtime).toHaveBeenCalledWith({ type: 'SAVE_CONFIG', patch: { trackObjects: true } });
});

it('distinguishes a short-read preview and explains the default timing', async () => {
  await mount({ page: { captureStage: 'preview', captured: false, dwellMs: 10002, truncated: true } });
  expect(el('pageMeta').textContent).toContain('已保存正文片段');
  expect(el('minDwell').querySelector('option[value="30000"]')?.textContent).toContain('10 秒');
});
