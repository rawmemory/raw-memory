import { afterEach, expect, it, vi } from 'vitest';
import { DEFAULT_SETTINGS, type PageLiveStatus } from '../src/types';

const { readFileSync } = await vi.importActual<{
  readFileSync(path: string, encoding: 'utf8'): string;
}>('node:fs');
const html = readFileSync('src/store/popup.html', 'utf8');
const el = (id: string) => document.getElementById(id)!;
const tick = () => new Promise<void>(resolve => setTimeout(resolve, 0));

async function mount(options: {
  enabled?: boolean; denied?: boolean; repair?: boolean; incognito?: boolean;
  language?: string; undoFails?: boolean; offline?: boolean; queued?: number; held?: number; page?: Partial<PageLiveStatus> | null;
  undoDenied?: boolean;
} = {}) {
  const tab = { id: 4, incognito: !!options.incognito, url: 'https://reading.example/article' };
  const settings = { ...DEFAULT_SETTINGS, enabled: !!options.enabled, blockedDomains: [] as string[],
    readerShare: false, trackLinks: false, trackFeed: false };
  let repair = !!options.repair, queuedCount = options.queued || 0;
  const runtime = vi.fn(async (msg: { type: string; share?: boolean; feed?: boolean; links?: boolean;
    unblock?: boolean; domain?: string }) => {
    switch (msg.type) {
      case 'READER_STATE': return { enabled: settings.enabled, repair };
      case 'READER_ENABLE':
        if (options.denied) return { ok: false, reason: 'permission_denied' };
        settings.enabled = true;
        settings.readerShare = !!msg.share;
        settings.trackLinks = !!msg.links;
        settings.trackFeed = !!msg.feed;
        return { ok: true };
      case 'READER_REPAIR': repair = false; return { ok: true };
      case 'READER_DISABLE': settings.enabled = false; return { ok: true };
      case 'GET_STATUS': return { online: !options.offline, settings, queuedCount, heldCount: options.held };
      case 'BLOCK_DOMAIN': settings.blockedDomains = msg.unblock ? [] : [msg.domain!]; return { ok: true };
      case 'FLUSH_SPOOL': queuedCount = 0; return { sent: 1, remaining: 0 };
      case 'REVOKE_EVENT': return options.undoDenied ? { ok: false, error: 'permission_denied' } :
        { ok: !options.undoFails, deleted: !options.undoFails };
      default: throw new Error('unexpected message');
    }
  });
  const send = vi.fn(async (_id: number, msg: { type: string }) => {
    if (msg.type === 'GET_PAGE_STATUS') return options.page === null ? null : {
      url: tab.url, hasSelection: true, dwellMs: 10_100, captured: true, captureStage: 'preview', ...options.page,
    };
    if (msg.type === 'CLIP_SELECTION') return { ok: true, spooled: !!options.offline, sourceId: 'fixture-clip' };
    if (msg.type === 'CAPTURE_NOW') return { ok: true };
    throw new Error('unexpected message');
  });
  const query = vi.fn(async () => [{ ...tab }]);
  const create = vi.fn(async () => ({}));
  vi.stubGlobal('chrome', { i18n: { getUILanguage: () => options.language || 'en' },
    runtime: { sendMessage: runtime }, tabs: { query, sendMessage: send, create } });
  vi.stubGlobal('document', new DOMParser().parseFromString(html, 'text/html'));
  await import('../src/store/popup');
  await tick();
  return { tab, query, send, create, runtime };
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.resetModules();
});

it('directs the user to Workbench for a clip the extension cannot revoke', async () => {
  await mount({ enabled: true, undoDenied: true });
  el('clip').click();
  await tick();
  el('undo').click();
  await tick();
  expect(el('feedback').hidden).toBe(false);
  expect(el('message').textContent).toContain('Undo unconfirmed. Check Workbench and delete the clip there if present.');
  expect(el('undo').hidden).toBe(true);
});

it('shows both the collection scope and destination before requesting access or reading any tab', async () => {
  const { runtime, query } = await mount({ denied: true });
  expect(el('welcome').hidden).toBe(false);
  expect(el('active').hidden).toBe(true);
  expect(el('welcome').textContent).toMatch(/URLs.*selected or copied text/s);
  expect(el('welcome').textContent).toContain('Raw Memory on your Mac');
  expect(el('welcome').querySelectorAll(':checked')).toHaveLength(0);
  expect(runtime.mock.calls).toEqual([[{ type: 'READER_STATE' }]]);
  el('accept').click();
  el('accept').click();
  await tick();
  expect(runtime).toHaveBeenCalledTimes(2);
  expect(runtime).toHaveBeenLastCalledWith({ type: 'READER_ENABLE', feed: false, links: false, share: false });
  expect(el('message').textContent).toContain('still off');
  expect(query).not.toHaveBeenCalled();
});

it('allows separate choices and resets every optional scope after withdrawal', async () => {
  const { runtime } = await mount({ language: 'zh-CN' });
  el('links').click();
  el('share').click();
  el('accept').click();
  await tick();
  expect(runtime).toHaveBeenCalledWith({ type: 'READER_ENABLE', links: true, share: true, feed: false });
  expect(el('active').hidden).toBe(false);
  expect(el('scope').textContent).toBe('按工作台权限 · 链接');
  el('stop').click();
  await tick();
  expect(runtime).toHaveBeenCalledWith({ type: 'READER_DISABLE' });
  expect(el('welcome').hidden).toBe(false);
  expect(el('welcome').querySelectorAll(':checked')).toHaveLength(0);
  expect(el('active').hidden).toBe(true);
});

it('never enables collection as part of settings repair', async () => {
  const { runtime, query } = await mount({ repair: true });
  expect(el('welcome').hidden).toBe(true);
  expect(el('repair').hidden).toBe(false);
  el('reset').click();
  await tick();
  expect(el('welcome').hidden).toBe(false);
  expect(runtime.mock.calls.map(c => c[0].type)).toEqual(['READER_STATE', 'READER_REPAIR', 'READER_STATE']);
  expect(query).not.toHaveBeenCalled();
});

it('distinguishes a preview from full text and sends withdrawal to the original clip tab', async () => {
  const { runtime, send } = await mount({ enabled: true });
  expect(el('snapshot').textContent).toBe('Preview saved · 10s in view');
  expect(el('scope').textContent).toContain('Private');
  expect(el('clip').hidden).toBe(false);
  el('clip').click();
  await tick();
  expect(send).toHaveBeenCalledWith(4, { type: 'CLIP_SELECTION', pageUrl: 'https://reading.example/article' });
  expect(el('undo').hidden).toBe(false);
  el('undo').click();
  await tick();
  expect(runtime).toHaveBeenCalledWith(expect.objectContaining({
    type: 'REVOKE_EVENT', sourceId: 'fixture-clip', clipTabId: 4,
  }));
  expect(el('message').textContent).toBe('Undone');
  expect(el('undo').hidden).toBe(true);
});

it('reports queued captures separately and updates the pending count after retry', async () => {
  const { runtime } = await mount({ enabled: true, offline: true, queued: 1, page: { spooled: true } });
  expect(el('delivery').textContent).toBe('Offline');
  expect(el('snapshot').textContent).toContain('Queued');
  expect(el('queue').textContent).toBe('1 pending');
  el('clip').click();
  await tick();
  expect(el('message').textContent).toBe('Waiting for delivery');
  el('retry').click();
  await tick();
  expect(runtime).toHaveBeenCalledWith({ type: 'FLUSH_SPOOL' });
  expect(el('queue').textContent).toBe('0 pending');
  expect(el('retry').hidden).toBe(true);
});

it('pauses only this host and hides manual captures while paused', async () => {
  const { runtime, send } = await mount({ enabled: true });
  send.mockClear();
  el('block').click();
  await tick();
  expect(runtime).toHaveBeenCalledWith({ type: 'BLOCK_DOMAIN', domain: 'reading.example', unblock: false });
  expect(el('pin').hidden && el('clip').hidden).toBe(true);
  expect(send).not.toHaveBeenCalled();
  expect(el('snapshot').textContent).toContain('Desktop history');
  el('block').click();
  await tick();
  expect(el('pin').hidden).toBe(false);
});

it('does not act on the next tab or route when the current page changes', async () => {
  const { tab, send, runtime } = await mount({ enabled: true });
  send.mockClear();
  tab.url += '/changed';
  el('pin').click();
  el('block').click();
  await tick();
  expect(send).not.toHaveBeenCalled();
  expect(runtime.mock.calls.some(c => c[0].type === 'BLOCK_DOMAIN')).toBe(false);
  expect(el('message').textContent).toContain('Could not complete');
});

it.each([{ incognito: true }, { page: null }, { page: { url: 'https://another.example/' } }])(
  'hides captures for excluded or unavailable pages (%j)', async options => {
    const { send } = await mount({ enabled: true, ...options });
    if ('incognito' in options) expect(send).not.toHaveBeenCalled();
    expect(el('pin').hidden && el('clip').hidden).toBe(true);
    expect(el('snapshot').textContent).not.toContain('saved');
  },
);

it('keeps the withdrawal action available after a transient failure', async () => {
  const { runtime } = await mount({ enabled: true, undoFails: true });
  el('clip').click();
  await tick();
  el('undo').click();
  await tick();
  expect(el('undo').hidden).toBe(false);
  el('undo').click();
  await tick();
  expect(runtime.mock.calls.filter(c => c[0].type === 'REVOKE_EVENT')).toHaveLength(2);
});

it('does not leave a stale pending message when the queue is empty', async () => {
  await mount({ enabled: true, offline: true, queued: 1 });
  el('clip').click();
  await tick();
  el('retry').click();
  await tick();
  expect(el('message').textContent).not.toContain('Waiting for delivery');
  expect(el('undo').hidden).toBe(false);
});


it.each([
  { page: { truncated: true }, snapshot: 'Partial page saved' },
  { page: { contentSource: 'metadata' as const }, snapshot: 'Page metadata saved' },
])('identifies the scope of a saved snapshot ($snapshot)', async ({ page, snapshot }) => {
  await mount({ enabled: true, page: { ...page, captureStage: undefined, hasSelection: false } });
  expect(el('snapshot').textContent).toContain(snapshot);
  expect(el('pin').classList.contains('primary')).toBe(true);
  expect(el('queue').hidden).toBe(true);
});

it('preserves explicit clip withdrawal across a site pause', async () => {
  const { runtime } = await mount({ enabled: true });
  el('clip').click();
  await tick();
  el('block').click();
  await tick();
  expect(el('undo').hidden).toBe(false);
  el('undo').click();
  await tick();
  expect(runtime).toHaveBeenCalledWith(expect.objectContaining({ type: 'REVOKE_EVENT', sourceId: 'fixture-clip' }));
});

it('keeps #block hidden on a supported feed site when feed tracking is disabled', async () => {
  vi.stubGlobal('__BROWSER_FEED_PROFILES__', [{
    schema: 1, name: 'fixture-feed', hosts: ['reading.example'],
    routes: ['/article'], exclude: [], root: 'main', card: 'article',
    text: 'p', author: 'h2', permalink: '/article', controls: {},
  }]);
  await mount({ enabled: true });
  expect(el('block').hidden).toBe(true);
});

it('does not claim a new save or replace the last withdrawal target without a clip receipt', async () => {
  const { send, runtime } = await mount({ enabled: true });
  el('clip').click();
  await tick();
  send.mockResolvedValueOnce({ ok: true });
  el('clip').click();
  await tick();
  expect(el('message').textContent).toContain('unconfirmed');
  expect(el('message').textContent).toContain('previous clip');
  expect(el('undo').hidden).toBe(false);
  el('undo').click();
  await tick();
  expect(runtime).toHaveBeenCalledWith(expect.objectContaining({ type: 'REVOKE_EVENT', sourceId: 'fixture-clip' }));
});

it('keeps #block hidden on a supported feed site when feed tracking is disabled', async () => {
  vi.stubGlobal('__BROWSER_FEED_PROFILES__', [{
    schema: 1, name: 'fixture-feed', hosts: ['reading.example'],
    routes: ['/article'], exclude: [], root: 'main', card: 'article',
    text: 'p', author: 'h2', permalink: '/article', controls: {},
  }]);
  await mount({ enabled: true });
  expect(el('block').hidden).toBe(true);
});

it('distinguishes saved pages from pins, and paused deliveries from retryable ones', async () => {
  await mount({ enabled: true, offline: true, language: 'zh-CN', queued: 3, held: 3,
    page: { dwellMs: 83_000, captureStage: undefined, hasSelection: false } });
  expect(el('snapshot').textContent).toContain('1 分 23 秒');
  expect(el('pin').textContent).toBe('标为重要');
  expect(el('queue').textContent).toContain('3 条已暂停');
  expect(el('retry').hidden).toBe(true);
  expect(el('open').textContent).toBe('重新连接');
});

it('keeps stop available on a failed status check without showing stale capture controls', async () => {
  const { runtime } = await mount({ enabled: true, offline: true, queued: 1 });
  const regular = runtime.getMockImplementation()!;
  runtime.mockImplementation(async msg => {
    if (msg.type === 'GET_STATUS') throw Error('disconnected');
    return regular(msg);
  });
  el('open').click();
  await tick();
  expect(el('delivery').textContent).toBe('Connection unconfirmed');
  expect(el('open').textContent).toBe('Reconnect');
  expect(el('pin').hidden && el('clip').hidden && el('retry').hidden).toBe(true);
  expect(el('active').hidden).toBe(false);
  el('stop').click();
  await tick();
  expect(el('welcome').hidden).toBe(false);
});
