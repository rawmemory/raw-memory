import { afterEach, expect, it, vi } from 'vitest';
import { broadcastSignalState, desktopMessage } from '../src/background';

afterEach(() => { vi.unstubAllGlobals(); });

it('limits AI setup checks to the desktop popup and the saved destination', async () => {
  const base = 'http://127.0.0.1:8976';
  const config = { hubUrl: base, enabled: true, aiSites: [] };
  const id = 'test-companion';
  const getURL = (name: string) => 'chrome-extension://' + id + '/' + name;
  const popup = { id, url: getURL('popup.html') };
  vi.stubGlobal('chrome', {
    runtime: { id, getURL },
    storage: { local: { get: async () => ({ context_hub_settings_v1: config }) } },
  });
  const request = vi.fn(async () => Response.json({ ready: true }));
  vi.stubGlobal('fetch', request);
  const msg = { type: 'CHECK_AI_CONNECTION', hubUrl: 'http://127.0.0.1:8741' };
  const reply = vi.fn();
  await desktopMessage(msg, { ...popup, tab: { id: 1 } as chrome.tabs.Tab }, reply);
  expect(reply).toHaveBeenLastCalledWith({ ok: false, error: 'forbidden' });
  expect(request).not.toHaveBeenCalled();
  await desktopMessage(msg, popup, reply);
  expect(reply).toHaveBeenLastCalledWith({ base, state: 'ready' });
  expect(request).toHaveBeenCalledExactlyOnceWith(base + '/api/v2/ai-chat/capture', expect.anything());
  config.enabled = false;
  await desktopMessage(msg, popup, reply);
  expect(reply).toHaveBeenLastCalledWith({ base, state: 'off' });
  expect(request).toHaveBeenCalledTimes(1);
});

it('does not replay an older active tab when an earlier lookup returns last', async () => {
  const tab = (id: number, active = true) => ({ id, windowId: 27, active });
  const query = vi.fn().mockResolvedValueOnce([tab(1)]).mockResolvedValueOnce([tab(2)]).mockResolvedValueOnce([tab(3)]);
  let finish!: () => void;
  const get = vi.fn().mockImplementationOnce(() => new Promise(resolve => {
    finish = () => resolve(tab(1, false));
  })).mockResolvedValue(tab(1, false));
  const sendMessage = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal('chrome', { tabs: { query, get, sendMessage } });
  await broadcastSignalState(27);
  const earlier = broadcastSignalState(27);
  await vi.waitFor(() => expect(get).toHaveBeenCalledTimes(1));
  await broadcastSignalState(27);
  sendMessage.mockClear();
  finish();
  await earlier;
  expect(sendMessage).not.toHaveBeenCalled();
});

const origin = 'https://form.example';
const tab = { id: 3, url: origin + '/form', active: true };
for (const type of ['VAULT_BLIND_FILL', 'VAULT_POLL_PENDING_FILL']) {
  it.each([
    { target: { ...tab, url: 'https://other.example/' }, bound: origin },
    { target: { ...tab, active: false }, bound: origin },
    { target: { ...tab, incognito: true }, bound: origin },
    { target: { ...tab, pendingUrl: origin + '/other' }, bound: origin },
    { target: tab, bound: 'https://other.example' },
    { target: tab, bound: '' },
    { target: tab, bound: origin },
  ])(type + ' delivers only to the intended top document %#', async ({ target, bound }) => {
    const sendMessage = vi.fn().mockResolvedValue({ filledFields: ['city'] });
    const get = vi.fn().mockResolvedValueOnce(tab).mockResolvedValue(target);
    const config = { context_hub_settings_v1: { vaultExtensionToken: 'fixture' } };
    vi.stubGlobal('chrome', {
      runtime: { id: 'test-ext-id', getURL: (p: string) => `chrome-extension://test-ext-id/${p}` },
      tabs: { get, sendMessage },
      storage: { local: { get: async () => config } },
    });
    vi.stubGlobal('fetch', async () => Response.json({
      ok: true, fields: { city: 'Sample' }, bound_origin: bound, has_pending: true,
    }));
    const reply = vi.fn();
    const popupSender = { id: 'test-ext-id', url: 'chrome-extension://test-ext-id/popup.html' };
    await desktopMessage({ type, grantToken: 'fixture', tabId: 3, pageUrl: tab.url }, popupSender, reply);
    if (target === tab && bound === origin) {
      expect(sendMessage).toHaveBeenCalledWith(3, expect.objectContaining({ boundOrigin: origin }), { frameId: 0 });
      expect(reply).toHaveBeenCalledWith(expect.objectContaining({ ok: true }));
    } else {
      expect(sendMessage).not.toHaveBeenCalled();
      expect(reply).toHaveBeenCalledWith(expect.objectContaining({ ok: false }));
    }
  });
}

it('checks the actual top document before accepting a bound fill', async () => {
  const onMessage = { addListener: vi.fn() };
  vi.stubGlobal('chrome', { runtime: { onMessage, id: 'test-companion' } });
  await import('../src/content');
  const listener = onMessage.addListener.mock.calls.at(-1)![0];
  const reply = vi.fn();
  const request = { type: 'APPLY_BLIND_FILL', boundOrigin: location.origin, fields: {} };
  for (const [msg, id] of [[{ ...request, boundOrigin: origin }, 'test-companion'], [request, 'other']]) {
    reply.mockClear();
    listener(msg, { id }, reply);
    expect(reply).toHaveBeenCalledWith(null);
  }
  reply.mockClear();
  listener(request, { id: 'test-companion' }, reply);
  expect(reply).toHaveBeenCalledWith({ filledFields: [], skippedFields: [] });
});

it('keeps pending global signals for windows unaffected by a newer tab activation', async () => {
  let release!: () => void;
  const a = { id: 4, windowId: 10, active: true };
  const b = { id: 5, windowId: 20, active: true };
  const query = vi.fn().mockImplementationOnce(() => new Promise(resolve => {
    release = () => resolve([a, b]);
  })).mockResolvedValue([{ ...b, id: 6 }]);
  const sendMessage = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal('chrome', { tabs: { query, sendMessage } });
  const global = broadcastSignalState();
  await broadcastSignalState(20);
  release();
  await global;
  expect(sendMessage.mock.calls.map(call => call[0])).toEqual([6, 4]);
});

it.each(['focus', 'idle'])('recovers the missing signal after a cold %s event', async (first) => {
  vi.resetModules();
  const listener = vi.fn();
  const sendMessage = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal('chrome', {
    windows: {
      onFocusChanged: { addListener: first === 'focus' ? listener : vi.fn() },
      getLastFocused: async () => ({ id: 47, focused: true }),
      WINDOW_ID_NONE: -1,
    },
    tabs: { query: async () => [{ id: 23, windowId: 47, active: true }], sendMessage },
    idle: { onStateChanged: { addListener: first === 'idle' ? listener : vi.fn() }, queryState: async () => 'active' },
  });
  await import('../src/background');
  listener.mock.calls[0][0](first === 'focus' ? 47 : 'active');
  await vi.waitFor(() => expect(sendMessage).toHaveBeenCalled(), { timeout: 500 });
  expect(sendMessage).toHaveBeenCalledWith(23, {
    type: 'SIGNAL_STATE', windowFocused: true, userActive: true,
  });
});

it('rejects a popup fill if the page changed before the initial tab lookup', async () => {
  const get = vi.fn().mockResolvedValue(tab);
  vi.stubGlobal('chrome', {
    runtime: { id: 'test-ext-id', getURL: (p: string) => `chrome-extension://test-ext-id/${p}` },
    tabs: { get },
    storage: { local: { get: async () => ({}) } },
  });
  const request = vi.fn(async () => Response.json({ ok: false }));
  vi.stubGlobal('fetch', request);
  const reply = vi.fn();
  const popupSender = { id: 'test-ext-id', url: 'chrome-extension://test-ext-id/popup.html' };
  await desktopMessage({ type: 'VAULT_BLIND_FILL', grantToken: 'fixture', tabId: 3, pageUrl: origin + '/old' }, popupSender, reply);
  expect(request).not.toHaveBeenCalled();
  expect(reply).toHaveBeenCalledWith(expect.objectContaining({ ok: false }));
});
