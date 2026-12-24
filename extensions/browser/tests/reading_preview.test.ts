// @vitest-environment-options {"url":"https://reading.example/story","pretendToBeVisual":true}
import { afterEach, expect, it, vi } from 'vitest';
import { readingPreview } from '../src/reading_preview';
import { DEFAULT_SETTINGS, type BrowserRawEvent, type PageLiveStatus } from '../src/types';

const text = 'This sample explains how a bird builds a nest, finds food and raises its young. ';
const page = () => readingPreview(document, location.href);

afterEach(() => {
  document.body.replaceChildren();
  document.title = '';
  vi.restoreAllMocks();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it('reads bounded article text without invoking a reader, cloning the DOM, or widening into other panes', () => {
  vi.spyOn(performance, 'now').mockReturnValue(0);
  const clone = vi.spyOn(document, 'cloneNode');
  document.body.innerHTML = `<p>private-page</p><main><article><p>${text}</p>
    <nav>private-nav</nav><aside>private-sidebar</aside><footer>private-footer</footer>
    <div hidden>private-hidden</div><span style="opacity:0">private-style</span>
    <div data-private>private-region</div><div role="textbox">private-input</div>
    <form><p>private-form</p></form><details>private-details</details>
    <p contenteditable>private-draft</p><div id="host">private-unslotted</div>
    <button>private-control</button><script>private-script</script>
    <p>access_<span>token</span>=sensitive-value</p><p>See https://example.org/info?token=private-link</p>
    </article></main>`;
  document.querySelector('#host')!.attachShadow({ mode: 'open' }).innerHTML = 'private-shadow';
  const preview = page()!;
  expect(preview.markdown).toContain(text.trim());
  expect(preview.markdown).toContain('[REDACTED_SECRET]');
  expect(JSON.stringify(preview)).not.toMatch(/private-|sensitive-value/);
  expect(clone).not.toHaveBeenCalled();
});

it('stops at the node and output caps without retaining a torn code point', () => {
  vi.spyOn(performance, 'now').mockReturnValue(0);
  document.body.innerHTML = '<main><p>' + 'x'.repeat(2047) + '🌊rest</p></main>';
  expect(page()?.markdown).toBe('x'.repeat(2047));
  document.body.innerHTML = '<main><p>' + text + '</p>' + '<br>'.repeat(260) + '<p>out-of-bounds</p></main>';
  expect(page()?.markdown).toBe(text.trim());
});

it('does not turn a private route, ambiguous feed or title-only shell into a preview', () => {
  document.body.innerHTML = '<article>' + text + '</article>';
  expect(readingPreview(document, 'https://reading.example/inbox')).toBeUndefined();
  expect(readingPreview(document, 'https://reading.example/docs?token=example')).toBeUndefined();
  document.title = text.trim();
  expect(page()).toBeUndefined();
  document.title = 'Index';
  document.body.innerHTML += '<article>another card</article>';
  expect(page()).toBeUndefined();
  document.body.innerHTML = '<div class="chat"><article>' + text + '</article></div>';
  expect(page()).toBeUndefined();
  document.body.innerHTML = '<p>' + text + '</p>';
  expect(page()).toBeUndefined();
});

it('keeps preview time, delivery and opt-outs scoped to this visit, even with a late reply', async () => {
  vi.useFakeTimers();
  const events: BrowserRawEvent[] = [];
  const settings = { ...DEFAULT_SETTINGS };
  let reply!: (r: { ok: boolean }) => void;
  let receive!: (msg: Record<string, unknown>, sender: object, reply: (r: PageLiveStatus) => void) => void;
  const sendMessage = async (msg: { type: string; event?: BrowserRawEvent }) => {
    if (msg.type === 'GET_CONFIG') return { settings, windowFocused: true, userActive: true };
    if (msg.type === 'INGEST_EVENT' && msg.event) {
      events.push(msg.event);
      if (msg.event.context.capture_stage) return new Promise(resolve => { reply = resolve; });
    }
    return { ok: true };
  };
  vi.stubGlobal('chrome', { runtime: { sendMessage,
    onMessage: { addListener: (listener: typeof receive) => { receive = listener; } },
  } });
  const active = (userActive: boolean) =>
    receive({ type: 'SIGNAL_STATE', windowFocused: true, userActive }, {}, () => {});
  const status = () => {
    let current!: PageLiveStatus;
    receive({ type: 'GET_PAGE_STATUS' }, {}, data => { current = data; });
    return current;
  };
  document.body.innerHTML = '<article><p>' + text.repeat(16) + '</p></article>';
  const listeners = vi.spyOn(document, 'addEventListener');
  await import('../src/content');
  await vi.advanceTimersByTimeAsync(6700);
  active(false);
  await vi.advanceTimersByTimeAsync(60_000);
  active(true);
  await vi.advanceTimersByTimeAsync(3299);
  expect(events).toHaveLength(0);
  await vi.advanceTimersByTimeAsync(1);
  expect(events).toHaveLength(1);
  expect(events[0].context.dwell_ms).toBe(10_000);
  await vi.advanceTimersByTimeAsync(20_000);
  expect(events).toHaveLength(2);
  expect(events[1].provenance.source_id).toBe(events[0].provenance.source_id);
  reply({ ok: true });
  await vi.advanceTimersByTimeAsync(0);
  expect(status().captured).toBe(true);
  expect(status().captureStage).toBeUndefined();
  expect(status().lastFormat).toBe('markdown');
  history.pushState(null, '', '/second');
  await vi.advanceTimersByTimeAsync(10_000);
  reply({ ok: true });
  await vi.advanceTimersByTimeAsync(0);
  expect(status().captureStage).toBe('preview');
  expect(events[2].provenance.source_id).not.toBe(events[0].provenance.source_id);
  history.pushState(null, '', '/third');
  expect(status().captured).toBe(false);
  await vi.advanceTimersByTimeAsync(9_999);
  history.pushState(null, '', '/fourth');
  settings.minDwellMs = 45_000;
  await vi.advanceTimersByTimeAsync(30_000);
  expect(events).toHaveLength(3);
  history.pushState(null, '', '/fifth');
  settings.minDwellMs = 30_000;
  settings.trackReading = false;
  await vi.advanceTimersByTimeAsync(15_000);
  expect(events).toHaveLength(3);
  settings.trackReading = true;
  for (const action of ['copy', 'selectionchange']) {
    const start = events.length;
    const trigger = action === 'copy' ? 'implicit_copy' : 'implicit_selection';
    history.pushState(null, '', '/' + action);
    await vi.advanceTimersByTimeAsync(10_000);
    expect(events).toHaveLength(start + 1);
    const preview = events.at(-1)!;
    expect(preview.context.capture_stage).toBe('preview');
    reply({ ok: true });
    await vi.advanceTimersByTimeAsync(0);
    const range = document.createRange();
    range.selectNodeContents(document.querySelector('p')!);
    const selection = window.getSelection()!;
    selection.removeAllRanges();
    selection.addRange(range);
    await vi.advanceTimersByTimeAsync(10);
    // Exercise the registered handler before the independent selection timer fires.
    const handle = listeners.mock.calls.find(([name]) => name === action)![1] as EventListener;
    handle({ isTrusted: true } as Event);
    await vi.advanceTimersByTimeAsync(action === 'copy' ? 1 : 1200);
    expect(events).toHaveLength(start + 3);
    expect(events.at(-2)).toMatchObject({ kind: 'excerpt', context: { capture_trigger: trigger } });
    expect(events.at(-1)).toMatchObject({
      kind: 'page_read', provenance: { source_id: preview.provenance.source_id },
      context: { capture_trigger: trigger, format: 'markdown' },
    });
    // A later selection excerpt can follow the copy, but must never start a second article extraction.
    if (action === 'copy') await vi.advanceTimersByTimeAsync(1200);
    expect(events.slice(start).filter(e => e.kind === 'page_read')).toHaveLength(2);
    expect(status().captureStage).toBeUndefined();
  }
  active(false);
});
