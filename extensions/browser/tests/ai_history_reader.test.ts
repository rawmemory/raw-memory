import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { readHistoryThread } from '../src/ai_history_reader';
import { readAiPage } from '../src/ai_sites';

const url = 'https://chatgpt.com/c/history-fixture';
const route = (value: string) => Object.defineProperty(document, 'URL', { value, configurable: true });
const enabled = async () => true;

beforeEach(() => {
  vi.useFakeTimers();
  route(url);
  document.title = 'Synthetic thread';
  document.body.innerHTML = '';
});

afterEach(() => {
  vi.useRealTimers();
  Reflect.deleteProperty(document, 'URL');
  document.body.innerHTML = '';
});

async function read(active = enabled) {
  const result = readHistoryThread(document, url, active);
  const observed = result.catch(() => null);
  await vi.runAllTimersAsync();
  await observed;
  return result;
}

function pair(n: number) {
  return `<div data-virtualized-turn><div data-talvt-turn-state="complete" data-created-at="1689999999">
    <div data-accepted-prompt-id="q${n}"><div><div data-user-message-bubble="true">Question</div></div></div>
    <div data-chatgpt-assistant-response><div data-response-body="think${n}">Internal</div></div>
    <div data-chatgpt-assistant-response data-final-response>
      <div data-response-body="a${n}">Answer</div>
    </div>
  </div></div>`;
}

function virtual(windows: string[], reverse = false, onStep?: () => void) {
  document.body.innerHTML = `<main style="display:none">${pair(90)}</main>
    <main><section data-app-action-timeline-scroll style="overflow-y:auto;flex-direction:${reverse ? 'column-reverse' : 'column'}">
      <div style="overflow:clip">${windows[0]}</div></section>
      <form><div contenteditable="true">${pair(91)}</div></form>
    </main>`;
  const host = document.querySelector('section')!;
  const range = 75 * (windows.length - 1);
  const moves: number[] = [];
  let offset = 0;
  Object.defineProperties(host, {
    clientHeight: {value: 100},
    scrollHeight: {value: 100 + range},
    scrollTop: {
      get: () => offset,
      set: (value: number) => {
        offset = value;
        if (moves.length) onStep?.();
        moves.push(value);
        host.firstElementChild!.innerHTML = windows[(value + (reverse ? range : 0)) / 75];
      },
    },
  });
  return moves;
}

describe('history thread reader', () => {
  it.each([true, false])('walks bottom to top and preserves repeated pairs with reverse=%s', async reverse => {
    const moves = virtual([pair(1) + pair(2), pair(2) + pair(3), pair(3) + pair(4)], reverse);
    expect(readAiPage(document, url)?.incomplete).toBe(true);
    const result = await read();
    expect(moves).toEqual(reverse ? [0, -75, -150] : [150, 75, 0]);
    expect(result.session).toBe('history-fixture');
    expect(result.incomplete).toBe(false);
    expect(result.turns.map(t => t.id)).toEqual(['q1','a1','q2','a2','q3','a3','q4','a4']);
    expect(result.turns.every(t => t.text === (t.role === 'user' ? 'Question' : 'Answer'))).toBe(true);
    expect(result.turns.every(t => t.at === undefined)).toBe(true);
  });

  it('keeps reading a progressing thread past 160 seconds and checks the lease throughout', async () => {
    const start = Date.now();
    const windows = Array.from({length:8}, (_,i) => pair(i) + pair(i+1));
    virtual(windows, false, () => vi.setSystemTime(Date.now() + 30_000));
    const active = vi.fn(enabled);
    const result = await read(active);
    expect(Date.now() - start).toBeGreaterThan(160_000);
    expect(active.mock.calls.length).toBeGreaterThan(windows.length);
    expect(result.turns.map(t => t.id)).toEqual(Array.from({length:9}, (_,i) => ['q'+i,'a'+i]).flat());
    expect(result.incomplete).toBe(false);
  });

  it.each([true, false])('keeps a stalled window only with a final lease, allowed=%s', async allowed => {
    virtual([pair(0)+pair(1),pair(1)], false, () => vi.setSystemTime(Date.now() + 50_000));
    let checks = 0;
    const result = read(async () => ++checks <= 2 || allowed);
    if (!allowed) await expect(result).rejects.toThrow('cancelled');
    else {
      const partial = await result;
      expect(partial.incomplete).toBe(true);
      expect(partial.turns.map(t => t.id)).toEqual(['q1','a1']);
    }
    expect(checks).toBe(3);
  });

  it('waits for hydration, a completed reply and late prepending at the top', async () => {
    setTimeout(() => {
      document.body.innerHTML = '<main>' + pair(2).replace('complete', 'streaming') + '</main>';
    }, 600);
    setTimeout(() => { document.querySelector('main')!.innerHTML = pair(2); }, 1250);
    setTimeout(() => { document.querySelector('main')!.innerHTML = pair(1) + pair(2); }, 1850);
    const result = await read();
    expect(result.turns.map(t => t.id)).toEqual(['q1', 'a1', 'q2', 'a2']);
    expect(result.incomplete).toBe(false);
  });

  it('reassembles 300 overlapping rounds without collapsing repeated responses', async () => {
    const windows = Array.from({length: 60}, (_, i) =>
      Array.from({length: i === 59 ? 5 : 6}, (_, j) => pair(i * 5 + j)).join(''));
    const moves = virtual(windows);
    const result = await read();
    expect(moves).toHaveLength(60);
    expect(result.incomplete).toBe(false);
    expect(result.turns.map(t => t.id)).toEqual(
      Array.from({length: 300}, (_, i) => ['q' + i, 'a' + i]).flat());
  }, 30_000);

  it('never publishes partial streaming answers, drafts or alternate tool text', async () => {
    virtual([pair(1).replace('complete', 'streaming')]);
    const result = await read();
    expect(result.incomplete).toBe(true);
    expect(result.turns).toEqual([{id:'q1', role:'user', text:'Question'}]);
  });

  it('uses a scoped timestamp and excludes shared row times', async () => {
    virtual([pair(1)
      .replace('data-accepted-prompt-id', 'data-created-at="1700000001" data-accepted-prompt-id')
      .replace('data-final-response>', 'data-final-response><time datetime="2024-01-02T01:00:00+01:00"></time>') +
      pair(2).replace('data-final-response>', 'data-final-response><time datetime="2024-01-01"></time>')]);
    const result = await read();
    expect(result.turns.map(t => t.at)).toEqual([1700000001000, 1704153600000, undefined, undefined]);
  });

  it('ignores dates quoted in the response or present in a cached transcript', async () => {
    document.body.innerHTML = '<main><div data-transcript-hidden="true">' + pair(3) + '</div>' +
      pair(1).replace('Answer', 'Answer<time datetime="2024-01-01T01:00:00Z"></time>') + '</main>';
    const result = await read();
    expect(result.turns.map(t => t.id)).toEqual(['q1','a1']);
    expect(result.turns.every(t => t.at === undefined)).toBe(true);
  });

  it('marks a nonoverlapping jump and a persistent load hint incomplete', async () => {
    virtual([pair(1), pair(3)]);
    const result = await read();
    expect(result.incomplete).toBe(true);
    expect(result.turns.map(t => t.id)).toEqual(['q1','a1','q3','a3']);
    virtual([pair(1) + '<button data-testid="load-more-messages">Earlier</button>']);
    expect((await read()).incomplete).toBe(true);
  });

  it('expands only a dedicated earlier-message control, once per new page', async () => {
    const button = '<button type="button" data-testid="load-more-messages">Load older messages</button>';
    document.body.innerHTML = '<main><section>' + pair(2) + button + '</section></main>';
    const old = document.querySelector('button')!;
    const clicked = vi.fn(() => {
      old.remove();
      setTimeout(() => {
        document.querySelector('section')!.insertAdjacentHTML('afterbegin', pair(1));
      }, 1200);
    });
    old.addEventListener('click', clicked);
    const result = await read();
    expect(clicked).toHaveBeenCalledTimes(1);
    expect(result.turns.map(t => t.id)).toEqual(['q1','a1','q2','a2']);
    expect(result.incomplete).toBe(false);

    document.body.innerHTML = '<main>' + pair(2).replace('Question', 'Question' + button) + '</main>';
    document.querySelector('button')!.addEventListener('click', clicked);
    expect((await read()).incomplete).toBe(true);
    expect(clicked).toHaveBeenCalledTimes(1);
  });

  it('does not click a busy pager or repeat a stalled request', async () => {
    document.body.innerHTML = '<main>' + pair(1) +
      '<button data-loading="true" data-testid="load-more-messages">加载更多消息</button></main>';
    const button = document.querySelector('button')!;
    const click = vi.fn();
    button.addEventListener('click', click);
    expect((await read()).incomplete).toBe(true);
    expect(click).not.toHaveBeenCalled();

    button.removeAttribute('data-loading');
    expect((await read()).incomplete).toBe(true);
    expect(click).toHaveBeenCalledTimes(1);
  });

  it('ignores unknown roles and keeps attachment and unknown-row gaps', async () => {
    virtual([pair(1).replace('Answer', 'Answer<img>') + '<div data-testid="conversation-turn-2">Unknown</div>']);
    const result = await read();
    expect(result.incomplete).toBe(true);
    expect(result.turns[1]).toMatchObject({text:'Answer', attachments:1});
  });

  it('does not combine anonymous overlapping windows by identical text', async () => {
    const anon = '<div data-virtualized-turn><p data-message-author-role="user">Prompt</p>' +
      '<p data-message-author-role="assistant">Reply</p></div>';
    virtual([anon + anon, anon + anon]);
    const result = await read();
    expect(result.incomplete).toBe(true);
    expect(result.turns).toHaveLength(4);
  });

  it('aborts on cancellation, route change and conflicting message identity', async () => {
    virtual([pair(1)]);
    await expect(read(async () => false)).rejects.toThrow('cancelled');
    setTimeout(() => route('https://chatgpt.com/c/other'), 100);
    await expect(read()).rejects.toThrow('changed');
    route(url);
    virtual([pair(1).replace('Answer', 'Conflicting'), pair(1)]);
    await expect(read()).rejects.toThrow('unreadable');
  });

  it('rejects anonymous sessions and unreadable or private surfaces', async () => {
    document.body.innerHTML = '<a href="/auth/login">Login</a>';
    await expect(read()).rejects.toThrow('login');
    document.body.innerHTML = '<main></main>';
    await expect(read()).rejects.toThrow('unreadable');
    document.body.innerHTML = '<main data-temporary-chat="true">' + pair(1) + '</main>';
    await expect(read()).rejects.toThrow('changed');
  });
});
