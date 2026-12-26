import { afterEach, describe, expect, it } from 'vitest';
import { readAiPage } from '../src/ai_sites';
import { acceptsAiBatch } from '../src/ai_delivery';
import { StableTurns } from '../src/ai_observer';
import { DEFAULT_SETTINGS } from '../src/types';

const url = 'https://yuanbao.tencent.com/chat/agent/fixture-session';
const row = (i: number, role: 'human' | 'ai', html: string) =>
  `<div class="agent-chat__list__item agent-chat__list__item--${role}"
    data-conv-id="fixture-session_${i}" data-conv-speaker="${role}"
    data-conv-idx="${i}" data-conv-sensitive="false">${html}</div>`;
function read(html: string, address = url) {
  document.body.innerHTML = '<main>' + html + '</main>';
  return readAiPage(document, address);
}
afterEach(() => document.body.replaceChildren());

describe('verified rendered order without native message IDs', () => {
  it('isolates final answers from reasoning, search cards, toolbar images and pagination controls', () => {
    const answer = '<div class="hyc-component-reasoner">' +
      '<div class="hyc-component-reasoner__think"><img>Trace</div>' +
      '<div class="hyc-card-box-process-list">Intermediate</div>' +
      '<div class="hyc-component-reasoner__text"><p>Result</p></div></div>' +
      '<div class="hyc-card-box-card-list"><img>Source preview</div>' +
      '<div class="hyc-content-option">Suggested prompt</div>' +
      '<div class="agent-chat__conv--ai__toolbar"><img><div class="PageTurning_page-turning__demo">1 / 2</div></div>';
    const page = read(row(1, 'human', 'Prompt') + row(2, 'ai', answer));
    expect(page?.turns).toEqual([
      {role: 'user', text: 'Prompt', rendered_index: 0},
      {role: 'assistant', text: 'Result', rendered_index: 1},
    ]);
    expect(page?.incomplete).toBe(true);
  });

  it('keeps link-only prompts as quotes, not instructions or images from the card', () => {
    const card = '<div class="agent-chat__conv--human"><div class="hyc-link-card">' +
      '<img><p class="hyc-link-card__right__title">Shared post</p>' +
      '<span class="hyc-link-card__right__app-name">App</span></div></div>';
    const page = read(row(1,'human',card) + row(2,'ai','Summary'));
    expect(page?.turns[0]).toEqual({
      role: 'user', rendered_index: 0, text: '> [分享链接]\n>\n> Shared post', attachments: 1,
    });
    expect(page?.incomplete).toBe(true);
    expect(read(row(1,'human',card.replace('<p ', '<p hidden ')))?.turns[0].text).toBe('> [分享链接]');
  });

  it('rejects stale, mixed, duplicate, descending or malformed positions', () => {
    const a = row(1, 'human', 'Prompt');
    const b = row(2, 'ai', 'Answer');
    for (const html of [
      a + b.replace('fixture-session', 'other'), b + a, a + a, a + b.replace('idx="2"', 'idx="1"'),
      a + b.replace('data-conv-speaker="ai"', ''), row(0, 'human', 'Prompt'),
      row(10000002, 'human', 'Prompt'), a + '<div class="agent-chat__list__item--ai">Reply</div>',
    ]) expect(read(html)).toBeNull();
  });

  it('marks gaps without including sensitive rows or conflicting speakers', () => {
    const p = read(row(2, 'human', 'Hidden').replace('sensitive="false"', 'sensitive="true"')
      + row(3,'ai','Conflict').replace('speaker="ai"', 'speaker="human"')
      + row(4,'human','Public'));
    expect(p?.turns).toEqual([{role:'user', text:'Public', rendered_index:3}]);
    expect(p?.incomplete).toBe(true);
  });

  it('settles position across windows, validates the batch and suppresses repeats', () => {
    const a = row(2,'human','Repeat'), b = row(3,'ai','Reply'), c = row(4,'human','Repeat');
    const stable = new StableTurns();
    const first = read(a + b);
    expect(first?.incomplete).toBe(true);
    stable.observe(first,url,0);
    expect(stable.observe(first,url,2000)[0].turns.map(t => t.index)).toEqual([1,2]);
    const next = read(b + c);
    stable.observe(next,url,3000);
    const output = stable.observe(next,url,5000);
    expect(output[0].turns.map(t => t.index)).toEqual([3]);
    const sender = {frameId:0, tab:{id:1,url,incognito:false} as chrome.tabs.Tab, url};
    const cfg = {...DEFAULT_SETTINGS, aiSites:['yuanbao']};
    expect(acceptsAiBatch(output[0],sender,cfg)).toBe(true);
    for (const patch of [{id:'native'}, {index:7}, {pair:'0123456789abcdef'}]) {
      const batch = {...output[0], turns:[{...output[0].turns[0], ...patch}]};
      expect(acceptsAiBatch(batch,sender,cfg)).toBe(false);
    }
    expect(stable.observe(next,url,8000)).toEqual([]);
  });
});

it('never attributes an answer to a generic Qianwen content wrapper', () => {
  const qwen = 'https://www.qianwen.com/chat/demo';
  for (const answer of ['answerItem-test', 'qk-markdown']) {
    const page = read('<div class="contentBox-demo">Layout' +
      '<div class="' + answer + '">Answer</div></div>', qwen);
    expect(page?.turns).toEqual([{role:'assistant',text:'Answer'}]);
    expect(page?.incomplete).toBe(true);
  }
  expect(read('<div class="contentBox-demo">Unverified</div>',qwen)).toBeNull();
});

it('does not turn a date in a Kimi answer into a message timestamp', () => {
  const page = read('<div class="chat-content-item-assistant">' +
    '<div class="markdown"><p>On <time datetime="2020-01-01T00:00:00Z">January 1</time></p></div></div>',
    'https://www.kimi.com/chat/demo');
  expect(page?.turns).toEqual([{role:'assistant',text:'On January 1'}]);
});

it('captures the visible code once and drops controls and diagram duplicates', () => {
  const page = read(row(1, 'human', 'Prompt') + row(2, 'ai',
    '<pre class="ybc-pre-component"><div class="hyc-common-markdown__code__hd">Switch</div>' +
    '<pre><code class="language-ts">let x = 1;\n  x++;</code></pre>' +
    '<span>Duplicate rendering</span></pre>'));
  expect(page?.turns[1].text).toBe('```ts\nlet x = 1;\n  x++;\n```');
});

it('leaves a gap for a thinking-only row and keeps the next prompt in its original slot', () => {
  const page = read(row(1, 'human', 'First') + row(2, 'ai',
    '<div class="hyc-component-reasoner__think">Intermediate</div>') + row(3, 'human', 'Next'));
  expect(page?.incomplete).toBe(true);
  expect(page?.turns.map(t => [t.rendered_index,t.text])).toEqual([[0,'First'],[2,'Next']]);
});
