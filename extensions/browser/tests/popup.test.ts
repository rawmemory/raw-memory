import { afterEach, expect, it, vi } from 'vitest';
import { AI_HOSTS } from '../src/ai_sites';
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
  page?: (Partial<PageLiveStatus> & { aiStatus?: { state: string; count: number } }) | null;
  aiQueue?: { pending: number; issue: string; rejected?: number; lastAckAt?: number; oldestPendingAt?: number; filtered?: number; writeFailedAt?: number };
  receiver?: () => unknown;
  activeHubUrl?: string;
  history?: (action: string) => unknown;
  settings?: Partial<ExtensionSettings>;
  queued?: number;
  held?: number;
  lost?: number;
  offline?: boolean;
  unavailable?: boolean;
  vaultOffline?: boolean;
  paired?: boolean;
  undoFails?: boolean;
  undoDenied?: boolean;
  focusable?: boolean;
} = {}) {
  const tab = { id: 7, url: options.url ?? 'https://reading.example/article', incognito: !!options.incognito };
  const settings = { ...DEFAULT_SETTINGS, ...options.settings };
  let aiQueue = options.aiQueue ?? { pending: 0, issue: '' };
  const page = options.page === null ? null : {
    url: tab.url, domain: 'reading.example', captured: true, dwellMs: 35_000,
    blocked: false, hasSelection: false, scrollable: true, scrollDepth: 0.5,
    excerptCount: 0, relatedCount: 0, contentSource: 'dom', ...options.page,
  } satisfies PageLiveStatus;
  const runtime = vi.fn(async (msg: { type: string; action?: string; patch?: Partial<ExtensionSettings> }) => {
    switch (msg.type) {
      case 'GET_STATUS':
        if (options.unavailable) throw new Error('fixture failure');
        return { online: !options.offline, activeHubUrl: options.activeHubUrl ?? settings.hubUrl,
          queuedCount: options.queued || 0, heldCount: options.held, lostCount: options.lost || 0, aiQueue, settings: { ...settings } };
      case 'CHECK_AI_CONNECTION':
        return options.receiver ? options.receiver() : { state: 'ready', base: settings.hubUrl };
      case 'FLUSH_AI':
        aiQueue = { pending: 0, issue: '' };
        return aiQueue;
      case 'AI_HISTORY_CONTROL': return options.history?.(msg.action!) ?? { ok: false };
      case 'FLUSH_SPOOL':
        return { sent: 0, remaining: options.queued || 0 };
      case 'SAVE_CONFIG':
        Object.assign(settings, msg.patch);
        return { settings: { ...settings } };
      case 'VAULT_PAIR_STATUS': return { online: !options.vaultOffline, paired: !!options.paired, pending: false };
      case 'REVOKE_EVENT': return options.undoDenied ? { ok: false, error: 'permission_denied' } : { ok: !options.undoFails };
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
  vi.stubGlobal('chrome', { runtime: { id: 'example-extension', sendMessage: runtime }, tabs: {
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
  vi.useRealTimers();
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

it.each(['auto', 'shareable'] as const)('explains connected assistants without another visibility layer for %s', async clipPrivacyTier => {
  const { runtime } = await mount({ settings: { clipPrivacyTier } });
  el('settingsBtn').click();
  expect(document.getElementById('clipPrivacyTier')).toBeNull();
  expect(el('legacyClipLimit').hidden).toBe(true);
  expect(el('agentNotice').textContent).toMatch(/手动连接的本机助手.*模型提供商.*远程访问需另行授权/);
  expect(el('settingsView').textContent).not.toMatch(/仅本机可见|内容仅存本机/);
  el('saveBtn').click();
  await settle();
  expect(runtime.mock.calls.filter(([msg]) => msg.type === 'SAVE_CONFIG')).toEqual([]);
});

it('keeps older clip restrictions through cancel and unrelated edits until an explicit opt-in', async () => {
  const { runtime } = await mount({ settings: { clipPrivacyTier: 'local_only' } });
  el('settingsBtn').click();
  expect(el('legacyClipLimit').hidden).toBe(false);
  expect(el('legacyClipHint').textContent).toContain('历史和待补传的剪藏不变');
  const approve = el('allowNewClips') as HTMLInputElement;
  expect(approve.checked).toBe(false);
  approve.click();
  el('backBtn').click();
  el('settingsBtn').click();
  expect(approve.checked).toBe(false);
  el('trackLinks').click();
  el('saveBtn').click();
  await settle();
  el('settingsBtn').click();
  expect(el('legacyClipLimit').hidden).toBe(false);
  approve.click();
  el('saveBtn').click();
  await settle();
  expect(runtime.mock.calls.filter(([msg]) => msg.type === 'SAVE_CONFIG')).toEqual([
    [{ type: 'SAVE_CONFIG', patch: { trackLinks: false } }],
    [{ type: 'SAVE_CONFIG', patch: { clipPrivacyTier: 'auto' } }],
  ]);
  el('settingsBtn').click();
  expect(el('legacyClipLimit').hidden).toBe(true);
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

it('gives an actionable Workbench fallback when permission to undo is denied', async () => {
  await mount({ page: { hasSelection: true }, undoDenied: true });
  el('clipSelectionBtn').click();
  await settle();
  el('undoClipBtn').click();
  await settle();
  expect(el('receipt').hidden).toBe(false);
  expect(el('feedback').textContent).toContain('未确认撤销，请在工作台核对并删除');
  expect(el('undoClipBtn').hidden).toBe(true);
  el('settingsBtn').click();
  expect(el('sidebarHint').textContent).toContain('手动配对 Vault');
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

const aiUrl = 'https://chatgpt.com/c/example';

it('shows missing approval even before a first message and pairs at the configured AI destination only', async () => {
  const base = 'http://127.0.0.1:8976';
  let state = 'approval';
  const { runtime, create, send } = await mount({
    url: aiUrl, settings: { hubUrl: base, ownerToken: 'fixture' },
    activeHubUrl: 'http://127.0.0.1:8741', receiver: () => ({ state, base }),
  });
  expect(el('status').textContent).toContain('在线');
  expect(el('aiReceiverHint').textContent).toContain('尚未授权');
  expect(el('pageMeta').textContent).toContain('已关闭');
  expect(runtime).toHaveBeenCalledWith({ type: 'CHECK_AI_CONNECTION' });
  el('openBtn').click();
  el('aiSettingsBtn').click();
  await settle();
  expect(el('aiReceiverStatus').textContent).toContain(base);
  el('aiPairBtn').click();
  await settle();
  expect(create.mock.calls).toEqual([
    [{ url: base + '/#channels/ai_chat' }],
    [{ url: base + '/#channels/ai_chat?pair=1' }],
  ]);
  state = 'ready';
  el('aiReceiverCheck').click();
  await settle();
  expect(el('aiReceiverStatus').textContent).toContain('接收端就绪');
  expect(el('pageMeta').textContent).toContain('已关闭');
  expect(send).not.toHaveBeenCalled();
  expect(runtime.mock.calls.map(([m]) => m.type)).not.toContain('SAVE_CONFIG');
  expect(runtime.mock.calls.map(([m]) => m.type)).not.toContain('FLUSH_AI');
});

it.each([
  ['disabled', '已关闭 AI 对话'], ['paused', '暂停采集'], ['unsupported', '不支持'],
  ['unavailable', '暂不可用'], ['offline', '无法连接'], ['unexpected', '无法确认'],
] as const)('surfaces %s without marking queued messages as delivered', async (state, label) => {
  await mount({
    url: aiUrl, settings: { aiSites: ['chatgpt'] }, page: { aiStatus: { state: 'queued', count: 2 } },
    aiQueue: { pending: 2, issue: '' }, receiver: () => ({ state, base: DEFAULT_SETTINGS.hubUrl }),
  });
  expect(el('aiReceiverHint').textContent).toContain(label);
  expect(el('aiReceiverHint').hasAttribute('data-issue')).toBe(true);
  expect(el('pageMeta').textContent).toContain('待补传');
});

it.each([undefined, { state: 'ready', base: 'http://127.0.0.1:8741' }, { ok: false }])(
  'does not infer approval from a missing or mismatched response %#', async reply => {
    await mount({ url: aiUrl, receiver: () => reply });
    expect(el('aiReceiverHint').textContent).toContain('无法确认');
  });

it.each([{ incognito: true }, { settings: { blockedDomains: ['chatgpt.com'] } }, { settings: { enabled: false } }])(
  'does not initiate AI setup on restricted pages %#', async options => {
    const { runtime } = await mount({ url: aiUrl, ...options });
    expect(el('aiReceiverHint').hidden).toBe(true);
    expect(runtime).not.toHaveBeenCalledWith({ type: 'CHECK_AI_CONNECTION' });
  });

it('keeps all AI providers off by default and saves only explicit choices', async () => {
  const { runtime, send } = await mount({ url: aiUrl });
  expect(send).not.toHaveBeenCalled();
  expect(el('pageMeta').textContent).toContain('已关闭');
  expect(el('captureBtn').hidden).toBe(true);
  el('aiSettingsBtn').click();
  expect((el('aiSection') as HTMLDetailsElement).open).toBe(true);
  const sites = [...el('aiSites').querySelectorAll('input')];
  expect(sites.map(s => s.value)).toEqual(Object.keys(AI_HOSTS));
  expect(sites.every(s => !s.checked)).toBe(true);
  sites[0].click();
  sites[3].click();
  el('saveBtn').click();
  await settle();
  expect(runtime).toHaveBeenCalledWith({ type: 'SAVE_CONFIG', patch: { aiSites: ['chatgpt', 'deepseek-web'] } });
});

it('allows opting out of the last AI provider and copying only the extension ID', async () => {
  const { runtime } = await mount({ settings: { aiSites: ['kimi'], ownerToken: 'fixture-owner' } });
  const writeText = vi.fn(async () => {});
  vi.stubGlobal('navigator', { clipboard: { writeText } });
  el('settingsBtn').click();
  expect((el('aiExtensionId') as HTMLInputElement).value).toBe('example-extension');
  el('copyAiIdBtn').click();
  await settle();
  expect(writeText).toHaveBeenCalledWith('example-extension');
  const kimi = el('aiSites').querySelector<HTMLInputElement>('[value="kimi"]')!;
  expect(kimi.checked).toBe(true);
  kimi.click();
  el('saveBtn').click();
  await settle();
  expect(runtime).toHaveBeenCalledWith({ type: 'SAVE_CONFIG', patch: { aiSites: [] } });
});

it.each([
  ['waiting', '等待'], ['saved', '已确认收到'], ['queued', '待补传'],
  ['error', '失败'], ['disabled', '未启用'], ['excluded', '不采集'],
])('uses AI status %s independently of generic web controls', async (state, label) => {
  const { create, send } = await mount({
    url: aiUrl, settings: { aiSites: ['chatgpt'] },
    page: { aiStatus: { state, count: 3 }, hasSelection: true, selectionPreview: 'Ignored' },
  });
  expect(el('pageMeta').textContent).toContain(label);
  expect(el('pageMeta').textContent).toContain('3 条');
  expect(el('captureBtn').hidden).toBe(true);
  expect(el('selectionClipBox').hidden).toBe(true);
  expect(el('noteBtn').hidden).toBe(true);
  expect(el('selectionPreview').textContent).toBe('');
  el('clipSelectionBtn').click();
  el('openBtn').click();
  await settle();
  expect(send).toHaveBeenCalledTimes(1);
  expect(create).toHaveBeenCalledWith({ url: 'http://127.0.0.1:8765/#channels/ai_chat' });
});

it.each(['https://chatgpt.com/share/example', aiUrl + '?temporary-chat=true'])(
  'never falls back to web capture on %s', async url => {
    const { send, runtime } = await mount({ url, settings: { aiSites: ['chatgpt'] } });
    expect(runtime).not.toHaveBeenCalledWith({ type: 'CHECK_AI_CONNECTION' });
    expect(send).not.toHaveBeenCalled();
    expect(el('pageMeta').textContent).toContain('不采集');
    expect(el('captureBtn').hidden).toBe(true);
  });

it('rejects stale status from a previous session', async () => {
  await mount({
    url: aiUrl, settings: { aiSites: ['chatgpt'] },
    page: { url: aiUrl + '-old', aiStatus: { state: 'saved', count: 10 } },
  });
  expect(el('pageMeta').textContent).not.toContain('已保存');
});

it('reports a pending authorization and retries only the local AI queue', async () => {
  const oldestPendingAt = 1700000000200;
  const { runtime } = await mount({ aiQueue: { pending: 4, issue: 'approval', oldestPendingAt } });
  expect(el('aiNotice').textContent).toContain('4 条');
  expect(el('aiNotice').textContent).toContain('授权');
  expect(el('aiQueueStatus').textContent).toContain(new Date(oldestPendingAt).toLocaleString('zh-CN', { hour12: false }));
  expect(el('queueDetails').hidden).toBe(true);
  el('settingsBtn').click();
  el('flushAiBtn').click();
  await settle();
  expect(runtime).toHaveBeenCalledWith({ type: 'FLUSH_AI' });
  expect(runtime).not.toHaveBeenCalledWith({ type: 'FLUSH_SPOOL' });
  expect(el('aiNotice').hidden).toBe(true);
  expect(el('aiQueueStatus').textContent).not.toContain('最早待补传');
  expect((el('flushAiBtn') as HTMLButtonElement).disabled).toBe(true);
});

it('surfaces a rejected row, filtered count and previous storage failure without exposing content', async () => {
  await mount({ aiQueue: { pending: 3, rejected: 1, issue: 'invalid', lastAckAt: 1700000000000,
    writeFailedAt: 1700000000200, filtered: 2 } });
  expect(el('aiNotice').textContent).toContain('其中 1 条被拒');
  const info = el('aiQueueStatus').textContent;
  expect(info).toContain('最近收到回执');
  expect(info).toContain('累计过滤 2');
  expect(info).toContain('曾入队失败');
});

it('does not leave a stale pending label after background recovery', async () => {
  await mount({ url: aiUrl, settings: { aiSites: ['chatgpt'] }, page: { aiStatus: { state: 'queued', count: 2 } },
    aiQueue: { pending: 0, issue: '', lastAckAt: 1700000000000 } });
  expect(el('pageMeta').textContent).toContain('当前无待补传批次');
});

const historyBase = {
  phase: 'off', found: 0, saved: 0, pending: 0, partial: 0, failed: 0, undated: 0, messages: 0,
  automatic: false, reason: '', updatedAt: 0, scanned: false,
};
const reply = (phase: string, extra = {}) => ({ ok: true, status: { ...historyBase, phase, ...extra } });
const historySite = { url: aiUrl, settings: { aiSites: ['chatgpt'] } };
const control = (action: string) => ({ type: 'AI_HISTORY_CONTROL', action });
const visible = (id: string) => !el('history' + id).closest('[hidden]');

async function showHistory() {
  el('historyBtn').click();
  await vi.waitFor(() => expect(el('historyPhase').textContent).not.toContain('检查进度中'));
}

it('requires a separate history action, with daily checks off by default and no secrets forwarded', async () => {
  const { runtime } = await mount({
    url: 'https://chatgpt.com/',
    settings: { aiSites: ['chatgpt'], ownerToken: 'fixture-owner', vaultExtensionToken: 'fixture-vault' },
    history: action => reply(action === 'start' ? 'done' : 'off'),
  });
  expect(visible('Btn')).toBe(true);
  expect(runtime).not.toHaveBeenCalledWith(expect.objectContaining({ type: 'AI_HISTORY_CONTROL' }));
  await showHistory();
  expect(runtime).toHaveBeenCalledWith(control('status'));
  expect(visible('Start')).toBe(true);
  expect(el('historySetup').textContent).toContain('分钟');
  expect(visible('DailyHint')).toBe(false);
  expect((el('historyDaily') as HTMLInputElement).checked).toBe(false);
  expect(runtime).not.toHaveBeenCalledWith(expect.objectContaining({ action: 'start' }));
  el('historyStart').click();
  el('historyStart').click();
  await settle();
  expect(runtime.mock.calls.filter(([m]) => m.action === 'start')).toEqual([
    [{ ...control('start'), tabId: 7, automatic: false }],
  ]);
  expect(visible('Refresh')).toBe(true);
  expect(visible('Start')).toBe(false);
  el('historyDaily').click();
  expect(visible('DailyHint')).toBe(true);
  expect(el('historyDailyHint').textContent).toContain('重新打开缺少可靠更新时间的会话');
  expect(visible('Start')).toBe(true);
  expect(visible('Refresh')).toBe(false);
  el('historyStart').click();
  await settle();
  expect(runtime).toHaveBeenCalledWith({ ...control('start'), tabId: 7, automatic: true });
});

it('separately authorizes expanded discovery and shows overlaps, skipped sessions and coverage limits', async () => {
  const { runtime } = await mount({ ...historySite, history: action => action === 'status' ? reply('off') : reply('done', {
    extended: true, scanned: true, skipped: 9, additional: 3, reason: 'partial',
    sources: { normal: 'unavailable', archived: 'visible', sidebar: 'visible', project: 'complete' },
    counts: { normal: 0, archived: 3, sidebar: 10, project: 4 },
  }) });
  await showHistory();
  expect((el('historyExtended') as HTMLInputElement).checked).toBe(false);
  el('historyExtended').click();
  el('historyStart').click();
  await settle();
  expect(runtime).toHaveBeenCalledWith({ ...control('start'), tabId: 7, automatic: false, extended: true });
  expect(el('historyCoverage').textContent).toContain('归档 3');
  expect(el('historyCoverage').textContent).toContain('普通列表 未核实');
  expect(el('historyCoverage').textContent).toContain('侧栏以外发现 3 个');
  expect(el('historyIncremental').textContent).toContain('跳过 9');
  expect(visible('Retry')).toBe(true);
  el('historyRescan').click();
  await settle();
  expect(runtime).toHaveBeenCalledWith({ ...control('rescan'), tabId: 7 });
});

it('does not authorize history by checking a site or saving popup settings', async () => {
  const { runtime } = await mount({ url: aiUrl, history: () => reply('off') });
  await showHistory();
  expect(visible('Start')).toBe(false);
  expect(el('historyHint').textContent).toContain('勾选');
  el('aiSites').querySelector<HTMLInputElement>('[value="chatgpt"]')!.click();
  expect(visible('Start')).toBe(false);
  el('saveBtn').click();
  await settle();
  expect(runtime).toHaveBeenCalledWith({ type: 'SAVE_CONFIG', patch: { aiSites: ['chatgpt'] } });
  expect(runtime).not.toHaveBeenCalledWith(expect.objectContaining({ action: 'start' }));
});

it.each([
  { url: aiUrl + '?temporary-chat=true' }, { url: 'https://chatgpt.com/share/example' },
  { url: 'https://example.org/' }, { url: aiUrl, incognito: true },
])('never offers to start a history job on a restricted tab $url', async opts => {
  const { runtime } = await mount({ ...historySite, ...opts, history: () => reply('off') });
  el('settingsBtn').click();
  el('historySection').querySelector('summary')!.click();
  await vi.waitFor(() => expect(el('historyPhase').textContent).not.toContain('检查进度中'));
  expect(visible('Start')).toBe(false);
  if (opts.incognito) expect(runtime).not.toHaveBeenCalledWith(control('status'));
  el('historyStart').click();
  await settle();
  expect(runtime).not.toHaveBeenCalledWith(expect.objectContaining({ action: 'start' }));
});

it('rejects a changed active tab and settings edits before starting', async () => {
  const { runtime, tab } = await mount({ ...historySite, history: () => reply('off') });
  await showHistory();
  el('enabled').click();
  expect(visible('Start')).toBe(false);
  el('enabled').click();
  expect(visible('Start')).toBe(true);
  vi.stubGlobal('chrome', { runtime: { sendMessage: runtime }, tabs: { query: async () => [{ ...tab, id: 8 }] } });
  el('historyStart').click();
  await settle();
  expect(runtime).not.toHaveBeenCalledWith(expect.objectContaining({ action: 'start' }));
  expect(el('historyHint').textContent).toContain('页面已改变');
});

it('shows partial coverage, missing times, failed counts and controls without exposing private labels', async () => {
  const data = {
    found: 12, saved: 8, partial: 3, failed: 2, pending: 2, messages: 52, undated: 14, scanned: true,
    errors: { timeout: 1, 'sensitive title': 1 }, automatic: true, updatedAt: 1700000000000,
  };
  const { runtime } = await mount({ ...historySite, history: action => {
    if (action === 'stop') return reply('off');
    if (action === 'pause') return reply('paused', data);
    return reply(action === 'status' || action === 'refresh' ? 'done' : 'reading', data);
  } });
  await showHistory();
  expect(el('historyFound').textContent).toBe('12');
  expect(el('historySaved').textContent).toBe('8');
  expect(el('historyPending').textContent).toBe('2');
  expect(el('historyGaps').textContent).toMatch(/3 个不完整.*2 个失败/);
  expect(el('historyMessages').textContent).toMatch(/52 条消息.*14 条缺少发送时间/);
  expect(el('historyReasons').textContent).toBe('超时 1');
  expect(el('historyScope').textContent).toContain('未列出的会话可能缺失');
  expect(el('historyUpdated').textContent).toContain('每日检查已开启');
  expect(el('historySection').textContent).not.toContain('sensitive title');
  for (const op of ['Refresh', 'Retry', 'Pause', 'Resume', 'Stop']) {
    expect(visible(op)).toBe(true);
    el('history' + op).click();
    await settle();
    const expected = control(op.toLowerCase());
    expect(runtime).toHaveBeenCalledWith(['Pause', 'Stop'].includes(op) ? expected : { ...expected, tabId: 7 });
  }
  expect(visible('Report')).toBe(false);
  expect(visible('Start')).toBe(true);
});

it.each([
  ['approval', '允许此扩展'], ['offline', '本机工作台'], ['login', '登录'], ['account', '原账号'],
  ['sensitive title', '无法确认'],
])('shows only actionable local guidance for a blocked history job %s', async (reason, label) => {
  await mount({ ...historySite, history: () => reply('blocked', { reason }) });
  await showHistory();
  expect(el('historyHint').textContent).toContain(label);
  expect(el('historyHint').textContent).not.toContain('sensitive title');
  expect(visible('Resume')).toBe(true);
  expect(visible('Stop')).toBe(true);
  expect(el('historyScope').textContent).toContain('尚未确认');
});

it.each([historyBase, undefined])('allows clearing unreadable progress even with status %j', async status => {
  let attempts = 0;
  const { runtime } = await mount({ ...historySite, history: action => {
    if (action === 'stop' && ++attempts === 2) return reply('off');
    return { ok: false, error: 'storage', status };
  } });
  await showHistory();
  expect(visible('Stop')).toBe(true);
  expect(visible('Setup')).toBe(false);
  expect(el('historyPhase').textContent).toContain('无法读取');
  expect(el('historyHint').textContent).toContain('清除进度');
  el('enabled').click();
  expect(visible('Stop')).toBe(true);
  el('historyStop').click();
  await settle();
  expect(runtime).toHaveBeenCalledWith(control('stop'));
  el('enabled').click();
  expect(visible('Stop')).toBe(true);
  expect(visible('Start')).toBe(false);
  el('historyStop').click();
  await settle();
  expect(visible('Stop')).toBe(false);
  expect(visible('Start')).toBe(true);
  expect(visible('Hint')).toBe(false);
  expect(runtime).not.toHaveBeenCalledWith(expect.objectContaining({ action: 'start' }));
});

it('discards old progress responses when the settings view closes', async () => {
  let release!: (s: unknown) => void;
  const { runtime } = await mount({ ...historySite, history: () => new Promise(resolve => { release = resolve; }) });
  el('historyBtn').click();
  await vi.waitFor(() => expect(runtime).toHaveBeenCalledWith(control('status')));
  el('backBtn').click();
  release(reply('reading'));
  await settle();
  expect(el('historyControls').hidden).toBe(true);
  expect(el('historyReport').hidden).toBe(true);
});

it('polls running jobs while expanded, stopping immediately after the user pauses', async () => {
  let reads = 0;
  const { runtime } = await mount({ ...historySite, history: action => {
    if (action === 'status') {
      reads++;
      return reads === 1 ? reply('discovering') : reply('reading', { found: 8, saved: 2, pending: 6 });
    }
    return reply('paused');
  } });
  vi.useFakeTimers();
  el('historyBtn').click();
  await vi.advanceTimersByTimeAsync(0);
  expect(el('historyPhase').textContent).toContain('查找');
  await vi.advanceTimersByTimeAsync(2100);
  expect(el('historyPhase').textContent).toContain('读取');
  expect(el('historyPending').textContent).toBe('6');
  el('historyPause').click();
  await vi.advanceTimersByTimeAsync(5000);
  expect(runtime).toHaveBeenCalledWith(control('pause'));
  expect(visible('Resume')).toBe(true);
  expect(reads).toBe(2);
});

it('keeps a failed start distinct from consent and never echoes untrusted errors', async () => {
  await mount({ ...historySite, history: action => action === 'status'
    ? reply('off') : { ok: false, error: 'sensitive label' } });
  await showHistory();
  el('historyStart').click();
  await settle();
  expect(el('historyPhase').textContent).toContain('未开启');
  expect(el('historyHint').textContent).toContain('无法确认');
  expect(el('historySection').textContent).not.toContain('sensitive label');
  expect(visible('Report')).toBe(false);
  expect(visible('Start')).toBe(true);
});

it.each([
  ['kimi', 'https://www.kimi.com/chat/fixture-id?chat_enter_method=sidebar', 'Kimi'],
  ['yuanbao', 'https://yuanbao.tencent.com/chat/agent-demo', '腾讯元宝'],
  ['qwen', 'https://www.qianwen.com/', '千问'],
  ['gemini-web', 'https://gemini.google.com/app', 'Gemini'],
  ['doubao', 'https://www.doubao.com/chat/', '豆包'],
  ['claude-web', 'https://claude.ai/new', 'Claude'],
  ['deepseek-web', 'https://chat.deepseek.com/', 'DeepSeek'],
])('only starts %s after explicit permission and hides unrelated list settings', async (site, url, label) => {
  const { runtime } = await mount({ url, settings: { aiSites: [site] }, history: a => reply(a === 'status' ? 'off' : 'done') });
  expect(visible('Btn')).toBe(true);
  await showHistory();
  expect(el('historySection').querySelector('summary')!.textContent).toContain(label);
  expect(visible('ScopeHint')).toBe(true);
  expect(visible('Extended')).toBe(false);
  expect(runtime).toHaveBeenCalledWith({ ...control('status'), site });
  expect(runtime).not.toHaveBeenCalledWith(expect.objectContaining({ action: 'start' }));
  el('historyStart').click();
  await settle();
  expect(runtime).toHaveBeenCalledWith({ ...control('start'), tabId: 7, automatic: false, site });
});

it.each(['http://LOCALHOST:8765', 'http://[::1]:8765'])('accepts %s custom loopback endpoint when saving settings', async hubUrl => {
  const { runtime } = await mount();
  el('settingsBtn').click();
  const endpoint = el('endpoint') as HTMLSelectElement;
  const address = el('hubUrl') as HTMLInputElement;
  endpoint.value = '';
  endpoint.dispatchEvent(new Event('change'));
  address.value = hubUrl;
  el('saveBtn').click();
  await settle();
  expect(runtime).toHaveBeenCalledWith({ type: 'SAVE_CONFIG', patch: { hubUrl } });
});
