import { afterEach, expect, it, vi } from 'vitest';
import { DEFAULT_SETTINGS, type ClipSelectionResult, type ExtensionSettings, type PageLiveStatus } from '../src/types';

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
  queued?: number;
  held?: number;
  lost?: number;
  offline?: boolean;
  unavailable?: boolean;
  vaultOffline?: boolean;
  paired?: boolean;
  undoFails?: boolean;
  focusable?: boolean;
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
        if (options.unavailable) throw new Error('fixture failure');
        return { online: !options.offline, activeHubUrl: settings.hubUrl,
          queuedCount: options.queued || 0, heldCount: options.held, lostCount: options.lost || 0, settings: { ...settings } };
      case 'FLUSH_SPOOL':
        return { sent: 0, remaining: options.queued || 0 };
      case 'SAVE_CONFIG':
        Object.assign(settings, msg.patch);
        return { settings: { ...settings } };
      case 'VAULT_PAIR_STATUS': return { online: !options.vaultOffline, paired: !!options.paired, pending: false };
      case 'REVOKE_EVENT': return { ok: !options.undoFails };
      default: return { ok: false };
    }
  });
  const send = vi.fn(async (_tabId: number, msg: { type: string }): Promise<PageLiveStatus | ClipSelectionResult | null> => {
    if (msg.type === 'GET_PAGE_STATUS') return page;
    if (msg.type === 'CLIP_SELECTION') return { ok: true, sourceId: 'fixture-clip' };
    if (msg.type === 'CAPTURE_NOW') return { ok: true, spooled: false };
    return { ok: false };
  });
  const create = vi.fn(async () => ({}));
  const query = vi.fn(async () => [tab]);
  vi.stubGlobal('chrome', { runtime: { sendMessage: runtime }, tabs: {
    query, sendMessage: send, create,
  } });
  // A fresh document per popup also isolates the module's DOMContentLoaded listener.
  const parsed = new DOMParser().parseFromString(html, 'text/html');
  if (options.focusable) {
    // Detached DOMParser documents have no browsing context and ignore focus().
    const frame = document.createElement('iframe');
    document.body.append(frame);
    const doc = frame.contentDocument!;
    doc.body.innerHTML = parsed.body.innerHTML;
    vi.stubGlobal('document', doc);
    vi.stubGlobal('HTMLDetailsElement', doc.defaultView!.HTMLDetailsElement);
  } else vi.stubGlobal('document', parsed);
  await import('../src/popup');
  document.dispatchEvent(new Event('DOMContentLoaded'));
  await settle();
  return { runtime, send, create, tab, page, query };
}

afterEach(() => {
  vi.unstubAllGlobals();
  document.querySelector('iframe')?.remove();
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


const escape = () => document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', cancelable: true }));
const disabled = (id: string) => (el(id) as HTMLButtonElement).disabled;

it('keeps undo scoped to the last explicit clip after settings or a transient failure', async () => {
  const options = { page: { hasSelection: true }, undoFails: true };
  const { runtime } = await mount(options);
  el('clipSelectionBtn').click();
  await settle();
  el('settingsBtn').click();
  escape();
  expect(el('undoClipBtn').hidden).toBe(false);
  el('undoClipBtn').click();
  await settle();
  expect(el('clipFeedback').textContent).toContain('重试');
  options.undoFails = false;
  el('undoClipBtn').click();
  await settle();
  expect(runtime.mock.calls.filter(([m]) => m.type === 'REVOKE_EVENT')).toEqual(
    Array(2).fill([expect.objectContaining({ sourceId: 'fixture-clip', clipTabId: 7 })]));
  expect(el('undoClipBtn').hidden).toBe(true);
  expect(disabled('clipSelectionBtn')).toBe(false);
});

it('dismisses an annotation with Escape and never submits a draft on a changed route', async () => {
  const { send, tab } = await mount();
  el('noteBtn').click();
  (el('pinNote') as HTMLInputElement).value = 'private fixture';
  escape();
  expect(el('noteBtn').getAttribute('aria-expanded')).toBe('false');
  expect((el('pinNote') as HTMLInputElement).value).toBe('');
  tab.url += '/changed';
  el('captureBtn').click();
  await settle();
  expect(send.mock.calls.flatMap(([, msg]) => msg.type)).toEqual(['GET_PAGE_STATUS']);
  expect(el('feedback').textContent).toContain('页面已改变');
});

it('clears unavailable page controls and allows an in-place retry with a fresh selection', async () => {
  const options = { page: { hasSelection: true, selectionPreview: 'private fixture' }, unavailable: false };
  await mount(options);
  el('noteBtn').click();
  options.unavailable = true;
  el('settingsBtn').click();
  el('saveBtn').click();
  await settle();
  expect(el('retryBtn').hidden).toBe(false);
  expect(el('selectionPreview').textContent).toBe('');
  expect(el('noteBtn').hidden && el('noteBox').hidden && disabled('clipSelectionBtn')).toBe(true);
  options.unavailable = false;
  el('retryBtn').click();
  await settle();
  expect(el('retryBtn').hidden).toBe(true);
  expect(el('selectionClipBox').hidden || disabled('clipSelectionBtn')).toBe(false);
});

it('takes the owner directly to pending deliveries without reporting a zero-item transfer as a save', async () => {
  const options = { offline: true, queued: 3, lost: 2 };
  const { runtime } = await mount(options);
  expect(el('queueNotice').textContent).toContain('累计丢弃 2 条');
  el('queueDetails').click();
  expect((el('connection') as HTMLDetailsElement).open).toBe(true);
  el('flushBtn').click();
  await settle();
  expect(el('feedback').textContent).toContain('仍有 3 条待补传');
  el('backBtn').click();
  options.offline = false;
  el('retryBtn').click();
  await settle();
  expect(disabled('openBtn')).toBe(false);
  expect(runtime.mock.calls.some(([m]) => m.type === 'SAVE_CONFIG')).toBe(false);
});

it('reveals an invalid custom address in collapsed diagnostics and saves only a corrected endpoint', async () => {
  const { runtime } = await mount();
  el('settingsBtn').click();
  const endpoint = el('endpoint') as HTMLSelectElement;
  const address = el('hubUrl') as HTMLInputElement;
  const panel = el('connection') as HTMLDetailsElement;
  panel.open = true;
  endpoint.value = '';
  endpoint.dispatchEvent(new Event('change'));
  expect(address.hidden).toBe(false);
  address.value = 'https://example.invalid';
  panel.open = false;
  el('saveBtn').click();
  await settle();
  expect(panel.open).toBe(true);
  expect(address.getAttribute('aria-invalid')).toBe('true');
  expect(runtime.mock.calls.some(([m]) => m.type === 'SAVE_CONFIG')).toBe(false);
  endpoint.value = 'http://127.0.0.1:8741';
  endpoint.dispatchEvent(new Event('change'));
  el('saveBtn').click();
  await settle();
  expect(runtime).toHaveBeenCalledWith({ type: 'SAVE_CONFIG', patch: { hubUrl: endpoint.value } });
});

it.each([{ incognito: true }, { url: 'chrome://extensions/' }])(
  'keeps both fill actions unavailable on a non-fillable page (%j)', async options => {
    const { runtime } = await mount(options);
    el('settingsBtn').click();
    el('vaultSection').querySelector('summary')!.click();
    await vi.waitFor(() => expect(el('vaultPairBadge').textContent).toContain('不支持填表'));
    expect(disabled('pullFillBtn') && disabled('blindFillBtn') && disabled('blindGrantToken')).toBe(true);
    expect(runtime.mock.calls.some(([m]) => m.type.startsWith('VAULT_'))).toBe(false);
  });

it('retries Vault without pairing automatically and clears a nested token on close', async () => {
  const options = { vaultOffline: true, paired: true };
  const { runtime } = await mount(options);
  el('settingsBtn').click();
  const header = el('vaultSection').querySelector('summary')!;
  header.click();
  await vi.waitFor(() => expect(el('retryVaultBtn').hidden).toBe(false));
  options.vaultOffline = false;
  el('retryVaultBtn').click();
  await settle();
  expect(disabled('pullFillBtn')).toBe(false);
  const manual = el('manualFill') as HTMLDetailsElement;
  manual.open = true;
  const field = el('blindGrantToken') as HTMLInputElement;
  field.value = 'fixture';
  header.click();
  await vi.waitFor(() => expect(field.value).toBe(''));
  expect(manual.open).toBe(false);
  expect(runtime.mock.calls.some(([m]) => /FILL|PAIR_START/.test(m.type))).toBe(false);
});

it.each([0, 1])('returns focus to diagnostics and keeps unsaved changes after flushing %i items', async sent => {
  const options = { focusable: true, queued: 1, offline: true };
  const { runtime, send } = await mount(options);
  send.mockResolvedValueOnce({ ok: true, spooled: true });
  el('captureBtn').focus();
  el('captureBtn').click();
  await settle();
  expect(document.activeElement).toBe(el('retryBtn'));
  expect(el('pinLabel').textContent).toContain('待补传');
  el('queueDetails').click();
  el('trackReading').click();
  el('flushBtn').focus();
  options.queued = 0;
  options.offline = false;
  runtime.mockResolvedValueOnce({ sent, remaining: 0 });
  el('flushBtn').click();
  await settle();
  expect(document.activeElement).toBe(el('connection').querySelector('summary'));
  escape();
  expect((el('connection') as HTMLDetailsElement).open).toBe(false);
  expect(el('settingsView').hidden).toBe(false);
  expect((el('trackReading') as HTMLInputElement).checked).toBe(false);
  el('backBtn').click();
  expect(el('pinLabel').textContent).toBe('标记待核对');
  expect(el('captureBtn').classList.contains('marked')).toBe(false);
  expect(disabled('captureBtn')).toBe(true);
});

it('keeps keyboard focus in the Vault section while checking the connection', async () => {
  const options = { focusable: true, vaultOffline: true };
  await mount(options);
  el('settingsBtn').click();
  const header = el('vaultSection').querySelector('summary')!;
  header.click();
  await vi.waitFor(() => expect(el('retryVaultBtn').hidden).toBe(false));
  options.vaultOffline = false;
  el('retryVaultBtn').focus();
  el('retryVaultBtn').click();
  await settle();
  expect(document.activeElement).toBe(header);
  escape();
  expect(el('settingsView').hidden).toBe(false);
});

it('does not discard a note or claim a failed or successful save when a clip receipt is lost', async () => {
  const { send } = await mount({ page: { hasSelection: true } });
  el('noteBtn').click();
  (el('pinNote') as HTMLInputElement).value = 'fixture draft';
  send.mockRejectedValueOnce(new Error('fixture channel closed'));
  el('clipSelectionBtn').click();
  await settle();
  expect(el('feedback').textContent).toContain('无法确认剪藏');
  expect((el('pinNote') as HTMLInputElement).value).toBe('fixture draft');
  expect(el('undoClipBtn').hidden).toBe(true);
});

it('does not offer a futile upload when all queued items are paused by policy', async () => {
  await mount({ queued: 4, held: 4 });
  expect(el('queueDetails').hidden).toBe(false);
  expect(el('spool').textContent).toContain('4 条已暂停');
  expect(el('flushBtn').hidden).toBe(true);
});

it('keeps retry available only for the permitted part of the queue', async () => {
  await mount({ queued: 5, held: 3 });
  expect(el('spool').textContent).toContain('待补传 2 条');
  expect(el('spool').textContent).toContain('3 条已暂停');
  expect(el('flushBtn').hidden).toBe(false);
});

it('keeps numeric hostname labels in reading order while preserving suffix ellipsis', async () => {
  await mount({ url: 'https://123.456.reading.example/' });
  expect(el('curDomain').querySelector('bdi[dir=ltr]')?.textContent).toBe('123.456.reading.example');
});

function deferred() {
  let resolve!: () => void;
  const wait = new Promise<void>(done => { resolve = done; });
  return { wait, resolve };
}

async function refreshPopup() {
  el('settingsBtn').click();
  el('saveBtn').click();
  await settle();
}

it('does not redirect an in-flight site pause to the new tab during a refresh', async () => {
  const { tab, page, query, runtime } = await mount();
  const pending = deferred();
  query.mockImplementationOnce(async () => { await pending.wait; return [tab]; });
  el('blockDomainBtn').click();
  tab.id++;
  page!.url = tab.url = 'https://other.example/b';
  await refreshPopup();
  pending.resolve();
  await settle();
  expect(runtime).not.toHaveBeenCalledWith(expect.objectContaining({ type: 'BLOCK_DOMAIN' }));
});

it.each(['captureBtn', 'clipSelectionBtn'])('keeps a late %s response off the new route', async id => {
  const { tab, page, send } = await mount({ page: { hasSelection: true }, focusable: true });
  const pending = deferred();
  send.mockImplementationOnce(async () => {
    await pending.wait;
    return { ok: true, sourceId: 'first-route' };
  });
  el(id).click();
  await settle();
  page!.url = tab.url += '/second';
  await refreshPopup();
  el('noteBtn').click();
  const note = el('pinNote') as HTMLInputElement;
  note.value = 'second draft';
  pending.resolve();
  await settle();
  expect(el('pinLabel').textContent).toBe('标为重要');
  expect(disabled('captureBtn') || disabled('clipSelectionBtn')).toBe(false);
  expect(note.value).toBe('second draft');
  expect(document.activeElement).toBe(note);
});

it('does not show or open a previous endpoint while checking the saved one', async () => {
  const { runtime, create } = await mount();
  const pending = deferred();
  const settings = { ...DEFAULT_SETTINGS, hubUrl: 'http://127.0.0.1:9999' };
  runtime.mockResolvedValueOnce({ settings }).mockImplementationOnce(async () => {
    await pending.wait;
    return { settings, online: false, activeHubUrl: settings.hubUrl, queuedCount: 0, heldCount: 0, lostCount: 0 };
  });
  el('settingsBtn').click();
  (el('endpoint') as HTMLSelectElement).value = '';
  (el('hubUrl') as HTMLInputElement).value = settings.hubUrl;
  el('saveBtn').click();
  await settle();
  el('openBtn').click();
  el('settingsBtn').click();
  expect((el('hubUrl') as HTMLInputElement).value).toBe(settings.hubUrl);
  expect(create).not.toHaveBeenCalled();
  pending.resolve();
  await settle();
  expect(el('status').textContent).toBe('本机离线');
  el('saveBtn').click();
  await settle();
  expect(runtime.mock.calls.filter(([m]) => m.type === 'SAVE_CONFIG')).toHaveLength(1);
});

it.each([0, 2])('separates paused items when flushing %i entries and keeps undo available', async sent => {
  const options = { queued: 5, held: 3, page: { hasSelection: true } };
  const { send, runtime } = await mount(options);
  send.mockResolvedValueOnce({ ok: true, spooled: true });
  el('captureBtn').click();
  await settle();
  send.mockResolvedValueOnce({ ok: true, spooled: true, sourceId: 'queued-clip' });
  el('clipSelectionBtn').click();
  await settle();
  expect(el('clipFeedback').textContent).toContain('待补传');
  el('queueDetails').click();
  options.queued = 3;
  runtime.mockResolvedValueOnce({ sent, remaining: options.queued });
  el('flushBtn').click();
  await settle();
  expect(el('feedback').textContent).toContain('3 条已暂停');
  expect(el('feedback').textContent).not.toContain('检查本机连接');
  expect(el('pinLabel').textContent).toBe('标记待核对');
  expect(el('clipFeedback').textContent).not.toContain('待补传');
  expect(el('undoClipBtn').hidden).toBe(false);
});

it('keeps an acknowledged clip receipt when an unrelated queue drains', async () => {
  const options = { queued: 1, page: { hasSelection: true } };
  await mount(options);
  el('clipSelectionBtn').click();
  await settle();
  el('queueDetails').click();
  options.queued = 0;
  el('flushBtn').click();
  await settle();
  expect(el('clipFeedback').textContent).toContain('已剪藏');
});

it('does not take focus from another button when a clip finishes', async () => {
  const { send } = await mount({ page: { hasSelection: true }, focusable: true });
  const pending = deferred();
  send.mockImplementationOnce(async () => {
    await pending.wait;
    return { ok: true, sourceId: 'focus-clip' };
  });
  el('clipSelectionBtn').focus();
  el('clipSelectionBtn').click();
  await settle();
  el('settingsBtn').focus();
  pending.resolve();
  await settle();
  expect(document.activeElement).toBe(el('settingsBtn'));
});

it('does not suppress the next selection on the same tab after a route change', async () => {
  const { page, tab, runtime } = await mount({ page: { hasSelection: true } });
  el('clipSelectionBtn').click();
  await settle();
  page!.url = tab.url += '/other';
  await refreshPopup();
  expect(disabled('clipSelectionBtn')).toBe(false);
  expect(el('clipFeedback').textContent).toContain('上次剪藏');
  el('undoClipBtn').click();
  await settle();
  expect(runtime).toHaveBeenCalledWith({ type: 'REVOKE_EVENT', sourceId: 'fixture-clip', clipTabId: 7 });
});

it('does not send a cancelled note while the active tab is still being checked', async () => {
  const { query, tab, send } = await mount();
  const pending = deferred();
  query.mockImplementationOnce(async () => { await pending.wait; return [tab]; });
  el('noteBtn').click();
  (el('pinNote') as HTMLInputElement).value = 'cancelled';
  el('captureBtn').click();
  escape();
  pending.resolve();
  await settle();
  expect(send).not.toHaveBeenCalledWith(7, expect.objectContaining({ note: 'cancelled' }));
});

it('drops a pending Vault request when the section closes during the tab check', async () => {
  const { query, runtime, tab } = await mount({ paired: true });
  el('settingsBtn').click();
  const header = el('vaultSection').querySelector('summary')!;
  header.click();
  await vi.waitFor(() => expect(disabled('pullFillBtn')).toBe(false));
  const pending = deferred();
  query.mockImplementationOnce(async () => { await pending.wait; return [tab]; });
  el('pullFillBtn').click();
  header.click();
  pending.resolve();
  await settle();
  expect(runtime).not.toHaveBeenCalledWith(expect.objectContaining({ type: 'VAULT_POLL_PENDING_FILL' }));
});

it.each([true, false])('only suggests reconnecting when offline is %s', async offline => {
  await mount({ queued: 2, offline });
  el('queueDetails').click();
  el('flushBtn').click();
  await settle();
  expect(el('feedback').textContent).toContain('仍有 2 条待补传');
  expect(el('feedback').textContent?.includes('请检查本机连接')).toBe(offline);
});

it('refuses a manual snapshot when navigation has begun but the old URL is still present', async () => {
  const { tab, send } = await mount();
  Object.assign(tab, { pendingUrl: 'https://reading.example/next' });
  el('captureBtn').click();
  await settle();
  expect(send).not.toHaveBeenCalledWith(tab.id, expect.objectContaining({ type: 'CAPTURE_NOW' }));
});
