// @vitest-environment-options {"url":"https://reading.example/article","pretendToBeVisual":true}
import { expect, it, vi } from 'vitest';
import { DEFAULT_SETTINGS, type BrowserRawEvent } from '../src/types';

it('captures normal foreground reading once with no popup, commands, or user gestures', async () => {
  vi.useFakeTimers();
  const events: BrowserRawEvent[] = [];
  const observations: BrowserRawEvent[] = [];
  type Listener = (msg: Record<string, unknown>, sender: object, reply: () => void) => void;
  let signal!: Listener;
  const sendMessage = async (msg: { type: string; event?: BrowserRawEvent; events?: BrowserRawEvent[] }) => {
    if (msg.type === 'OBSERVATIONS') observations.push(...msg.events!);
    if (msg.type === 'GET_CONFIG') {
      return { settings: DEFAULT_SETTINGS, incognito: false, windowFocused: true, userActive: true };
    }
    if (msg.type === 'INGEST_EVENT' && msg.event) events.push(msg.event);
    return { ok: true, items: [] };
  };
  vi.stubGlobal('chrome', { runtime: { sendMessage,
    onMessage: { addListener: (listener: Listener) => { signal = listener; } },
  } });
  vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('No network in this fixture')));
  const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
  try {
    document.title = 'Reading sample';
    document.body.innerHTML = '<article><h1>Reading sample</h1><p>' +
      'A short chapter about the changing seasons and local bird migrations. '.repeat(12) +
      '</p></article>';
    // Only the content script boots. Time in a background tab must not count.
    await import('../src/content');
    await vi.advanceTimersByTimeAsync(60_000);
    visibility.mockReturnValue('visible');
    document.dispatchEvent(new Event('visibilitychange'));
    await vi.advanceTimersByTimeAsync(29_999);
    expect(events).toHaveLength(0);
    await vi.advanceTimersByTimeAsync(3_001);
    expect(events).toHaveLength(1);
    expect(events[0]).toMatchObject({
      kind: 'page_read',
      context: {
        capture_trigger: 'implicit_dwell', content_source: 'dom',
        interactions: { selection_count: 0, copy_count: 0 },
      },
      content: { text: expect.stringContaining('bird migrations') },
    });
    expect(events[0].context.dwell_ms).toBeGreaterThanOrEqual(30_000);
    expect(events[0].context.dwell_ms).toBeLessThanOrEqual(33_000);
    expect(events[0].context.latin_words).toBeGreaterThan(100);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(observations.map(e => e.context.dwell_ms)).toEqual([60_000]);
    const signals = (windowFocused: boolean, userActive: boolean) =>
      signal({ type: 'SIGNAL_STATE', windowFocused, userActive }, {}, () => {});
    signals(true, false);
    expect(observations.at(-1)?.context).toMatchObject({ dwell_ms: 93_000, boundary: 'idle', focus_count: 1 });
    expect(vi.getTimerCount()).toBe(0);
    await vi.advanceTimersByTimeAsync(3600_000);
    signals(true, true);
    window.dispatchEvent(new Event('pageshow'));
    await vi.advanceTimersByTimeAsync(2000);
    signals(false, true);
    expect(observations.at(-1)?.context).toMatchObject({ dwell_ms: 95_000, boundary: 'blur', focus_count: 2 });
    await vi.advanceTimersByTimeAsync(300_000);
    signals(true, true);
    await vi.advanceTimersByTimeAsync(385_000);
    window.dispatchEvent(new Event('pagehide'));
    window.dispatchEvent(new Event('pagehide'));
    expect(observations.at(-1)?.context).toMatchObject({ dwell_ms: 480_000, boundary: 'pagehide', focus_count: 3 });
    expect(observations).toHaveLength(10);
    expect(new Set(observations.map(e => e.provenance.source_id)).size).toBe(1);
    expect(observations.every(e => e.content.text === '' && e.privacy?.tier === 'local_only')).toBe(true);
    expect(vi.getTimerCount()).toBe(0);
    await vi.advanceTimersByTimeAsync(0);
    expect(events).toHaveLength(1);
  } finally {
    visibility.mockRestore();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  }
});
