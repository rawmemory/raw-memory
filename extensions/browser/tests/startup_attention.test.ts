// @vitest-environment-options {"url":"https://reading.example/article","pretendToBeVisual":true}
import { expect, it, vi } from 'vitest';
import { DEFAULT_SETTINGS, type PageLiveStatus } from '../src/types';

it.each(['blur', 'idle'])('keeps a newer %s while the initial visit registration is pending', async reason => {
  vi.resetModules();
  vi.useFakeTimers();
  type Listener = (msg: Record<string, unknown>, sender: object, reply: (value: PageLiveStatus) => void) => void;
  let receive!: Listener;
  let finish!: () => void;
  const writes: string[] = [];
  const sendMessage = async (msg: { type: string }) => {
    if (msg.type === 'GET_CONFIG') {
      return new Promise(resolve => {
        finish = () => resolve({ settings: DEFAULT_SETTINGS, incognito: false, windowFocused: true, userActive: true });
      });
    }
    if (msg.type === 'INGEST_EVENT' || msg.type === 'OBSERVATIONS') writes.push(msg.type);
    return { ok: true, items: [] };
  };
  vi.stubGlobal('chrome', { runtime: { sendMessage,
    onMessage: { addListener: (listener: Listener) => { receive = listener; } },
  } });
  vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('No network in this fixture')));
  const signal = (windowFocused: boolean, userActive = true) =>
    receive({ type: 'SIGNAL_STATE', windowFocused, userActive }, {}, () => {});
  const dwell = () => {
    let ms = -1;
    receive({ type: 'GET_PAGE_STATUS' }, {}, status => { ms = status.dwellMs; });
    return ms;
  };
  try {
    document.body.innerHTML = '<article><p>' + 'Maple Valley spring hiking guide. '.repeat(40) + '</p></article>';
    await import('../src/content');
    expect(document.visibilityState).toBe('visible');
    signal(reason !== 'blur', reason !== 'idle');
    finish();
    await vi.advanceTimersByTimeAsync(70_000);
    expect(dwell()).toBe(0);
    expect(writes).toEqual([]);
    expect(vi.getTimerCount()).toBe(0);
    signal(true);
    await vi.advanceTimersByTimeAsync(2_000);
    signal(false);
    await vi.advanceTimersByTimeAsync(70_000);
    expect(dwell()).toBe(2_000);
  } finally {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  }
});
