import { afterEach, describe, expect, it, vi } from 'vitest';
import { current, fromPopup, permits, READ, same, SETTINGS } from '../src/visible-chat/gate';
import { aiSession, fileRoute } from '../src/visible-chat/routes';
import { readAiPage } from '../src/visible-chat/sites';
import { isDomainBlocked } from '../src/sanitizer';

// Public hostnames are adapter constants. The test never navigates or contacts a site.
const fixtures = [
  ['chatgpt', 'chatgpt.com/c/', '<div data-message-author-role="user">Question</div>',
    '<div data-message-author-role="assistant">Answer</div>'],
  ['claude-web', 'claude.ai/chat/', '<div data-testid="user-message">Question</div>',
    '<div data-testid="assistant-message">Answer</div>'],
  ['gemini-web', 'gemini.google.com/app/', '<user-query>Question</user-query>',
    '<model-response>Answer</model-response>'],
  ['deepseek-web', 'chat.deepseek.com/a/chat/s/', '<div class="ds-user-message">Question</div>',
    '<div class="ds-assistant-message">Answer</div>'],
  ['doubao', 'www.doubao.com/chat/', '<div data-testid="send_message">Question</div>',
    '<div data-testid="receive_message">Answer</div>'],
  ['kimi', 'www.kimi.com/chat/', '<div class="chat-content-item-user">Question</div>',
    '<div class="chat-content-item-assistant">Answer</div>'],
  ['qwen', 'chat.qwen.ai/c/', '<div class="qwen-chat-message-user">Question</div>',
    '<div class="qwen-chat-message-assistant">Answer</div>'],
  ['yuanbao', 'yuanbao.tencent.com/chat/demo/', '<div class="agent-chat__list__item--human">Question</div>',
    '<div class="agent-chat__list__item--ai">Answer</div>'],
] as const;
const url = 'https://chatgpt.com/c/map-1';
const question = '<div data-message-role="user">Question</div>';

function page(content: string, href = url, source = href) {
  Object.defineProperty(document, 'URL', { configurable: true, value: source });
  document.body.innerHTML = '<main>' + content + '</main>';
  return readAiPage(document, href);
}

afterEach(() => {
  document.body.innerHTML = '';
  Reflect.deleteProperty(document, 'URL');
  vi.unstubAllGlobals();
});

describe('owner-selected visible transcript', () => {
  it.each(fixtures)('requires role evidence on %s and excludes the generic reader', (provider, path, q, a) => {
    const href = 'https://' + path + 'map-1';
    expect(isDomainBlocked(href, [])).toBe(true);
    expect(fileRoute(href, [])).toBe(true);
    const record = page(q + a, href);
    expect(record).toMatchObject({ provider, session: 'map-1', turns: [
      { role: 'user', text: 'Question' }, { role: 'assistant', text: 'Answer' },
    ] });
    expect(page('<article>Some text</article>', href)).toBeNull();
  });

  it('drops drafts, private controls, hidden subtrees, attachments, role conflicts and link targets', () => {
    const result = page(`
      <nav>${question}</nav><aside>${question}</aside><form>${question}</form>
      <div style="opacity:0">${question}</div><div contenteditable>${question}</div>
      <div data-sensitive>${question}</div><div hidden>${question}</div>
      <div data-message-role="user">Prompt
        <span style="display:none">hidden</span><span role="textbox">Draft</span>
        <a href="https://fixture.invalid/private">link label</a>
        <img src="data:," alt="filename">
      </div>
      <div data-message-role="assistant"><code>formula</code>
        <div data-testid="thinking">reasoning</div><button>Retry</button>
      </div>
      <div data-message-role="user" data-role="assistant" data-message-id="a">ambiguous</div>
      <div data-message-role="assistant" data-message-author-role="user">ambiguous</div>
    `);
    expect(result?.turns).toHaveLength(2);
    expect(result?.turns[0]).toMatchObject({ attachments: 1, role: 'user' });
    expect(result?.turns[0].text).toContain('link label');
    expect(result?.turns[1].text).toContain('formula');
    expect(JSON.stringify(result)).not.toMatch(/Draft|hidden|filename|data:,|private|reasoning|Retry|ambiguous/);
    expect(result?.incomplete).toBe(true);
  });

  it('requires the actual visible document and route to agree', () => {
    for (const other of ['https://fixture.invalid/', url + 'next', url + '#temporary', url + '?tracking=1']) {
      expect(page(question, url, other)).toBeNull();
    }
    expect(page('<section data-session-id="another">' + question + '</section>',
      'https://chat.qwen.ai/c/map-1')).toBeNull();
    expect(page('<section data-conv-id="another">' + question + '</section>',
      'https://claude.ai/chat/map-1')).toBeNull();
    expect(page(question + '</main><main>' + question)).toBeNull();
    expect(page('<div data-temporary-chat="true"></div>' + question)).toBeNull();
  });

  it('rejects mixed author tags even when a provider-specific class supplies just one role', () => {
    const bad = '<div class="ds-user-message" data-message-author-role="assistant">ambiguous</div>';
    expect(page(bad, 'https://chat.deepseek.com/a/chat/s/map-1')).toBeNull();
    expect(page('<div data-message-role="assistant"><div data-message-author-role="user">other</div></div>')).toBeNull();
  });

  it('exposes partial limits and pending status without treating a hidden stop as streaming', () => {
    const answer = '<div data-message-role="assistant">Answer</div>';
    expect(page(question + answer + '<button data-testid="stop-button"></button>')?.turns[1].pending).toBe(true);
    expect(page(question + answer + '<button hidden data-testid="stop-button"></button>')?.turns[1].pending).toBeUndefined();
    expect(page(question + '<div data-message-role="assistant" data-is-streaming="true">Final?</div>')
      ?.turns[1].pending).toBe(true);
    const long = page('<div data-message-role="user">' + 'a'.repeat(61000) + '</div>');
    expect(long?.turns[0]).toMatchObject({ truncated: true });
    expect(long?.turns[0].text).toHaveLength(60000);
    expect(() => page(question.repeat(501))).toThrow('limit');
  });

  it('never treats temporary, ambiguous, private or unrelated pages as exportable conversations', () => {
    for (const value of [
      url.replace('https:', 'http:'), url.replace('.com/', '.com.evil.invalid/'),
      url.replace('.com/', '.com./'), url.replace('.com/', '.com:3210/'),
      url.replace('map-1', 'new'), url.replace('/c/', '/share/'), url.replace('/c/', '/settings/'),
      url + '#incognito', url + '?private=true', url + '?temporary-chat=true', url + '?x=1',
      url + '?share_id=demo', url + '?mode=private', url + '/other', url + '?session_id=map-1',
      'https://www.qianwen.com/chat/workbench?conversation_id=a&conversation_id=b',
    ]) expect(fileRoute(value, [])).toBe(false);
    expect(aiSession('https://claude.ai/code/session_example')).toBe('session_example');
    expect(fileRoute('https://gemini.google.com/app/gem/garden/map-1', [])).toBe(true);
    // P2 #9: Qwen workbench allowlisted session/conversation query params are accepted, while secret values stay blocked
    expect(fileRoute('https://www.qianwen.com/chat/workbench?session_id=abc123', [])).toBe(true);
    expect(fileRoute('https://www.qianwen.com/chat/workbench?sessionId=abc123', [])).toBe(true);
    expect(fileRoute('https://www.qianwen.com/chat/workbench?conversation_id=conv_9', [])).toBe(true);
    expect(fileRoute('https://www.qianwen.com/chat/workbench?conversationId=conv_9', [])).toBe(true);
    expect(
      fileRoute('https://www.qianwen.com/chat/workbench?session_id=sk-proj-abcdefghijklmnopqrstuvwxyz123456', []),
    ).toBe(false);
  });

  it('requires an enabled readable policy, including parent rules for exact subdomains', () => {
    const sample = 'https://www.kimi.com/chat/synth';
    expect(permits(sample, undefined)).toBe(true);
    for (const config of [
      null, 1, false, { enabled: false }, { enabled: 'yes' }, { blockedDomains: 'kimi.com' },
      ...[['kimi.com'], ['*.kimi.com'], ['www.kimi.com.'], ['bad/rule'], [''], [3]]
        .map(blockedDomains => ({ blockedDomains })),
    ]) expect(permits(sample, config)).toBe(false);
  });

  it('accepts only the extension popup and the active ordinary tab', async () => {
    const tab = { url, id: 14, active: true, status: 'complete', incognito: false, windowId: 7 };
    const origin = 'chrome-extension://sample/';
    const tabs = { query: vi.fn(async () => [tab]) };
    vi.stubGlobal('chrome', { tabs, runtime: { id: 'sample', getURL: (s: string) => origin + s },
      storage: { local: { get: async () => ({ [SETTINGS]: { enabled: true } }) } } });
    const sender = { id: 'sample', url: origin + 'popup.html' };
    const msg = { type: READ, url };
    expect(fromPopup(msg, sender)).toBe(true);
    for (const change of [{ id: 'wrong' }, { frameId: 2 }, { url }, { url: sender.url + '#page' }, { tab: {} as chrome.tabs.Tab }]) {
      expect(fromPopup(msg, { ...sender, ...change })).toBe(false);
    }
    expect(fromPopup({ ...msg, type: 'other' }, sender)).toBe(false);
    expect(fromPopup({ ...msg, url: url + '?x=1' }, sender)).toBe(false);
    const target = await current();
    expect(target).toEqual({ url, id: 14, windowId: 7 });
    for (const change of [{ windowId: 9 }, { url: url + '2' }, { id: 12 }]) {
      expect(same(target!, { ...tab, ...change })).toBe(false);
    }
    for (const change of [{ active: false }, { incognito: true }, { status: 'loading' }, { pendingUrl: url }, { id: -1 }]) {
      tabs.query.mockResolvedValueOnce([{ ...tab, ...change }]);
      expect(await current()).toBeNull();
    }
  });
});

it.each([
  '<div data-message-role="assistant" data-is-streaming="true"></div>',
  '<div data-message-role="assistant" data-is-streaming="true"><i data-testid="thinking">reasoning</i></div>',
  '<section data-testid="conversation-turn-2"><div data-message-role="assistant">Draft</div><i data-streaming="true"></i></section>',
  '<div data-message-role="assistant" data-message-id="x">First</div><div data-message-role="assistant" data-message-id="x" data-streaming="true">Next</div>',
])('blocks a partial export while a visible answer is still streaming (%#)', markup => {
  const result = page(question + markup);
  expect(result?.turns.some(t => t.pending)).toBe(true);
  expect(JSON.stringify(result)).not.toContain('reasoning');
  const hidden = page(question + '<div hidden>' + markup + '</div>');
  expect(hidden?.turns.some(t => t.pending)).toBe(false);
});

it('never attributes a nested model response to the surrounding user query', () => {
  const result = page('<user-query>Question<model-response>Answer</model-response></user-query>',
    'https://gemini.google.com/app/map-1');
  expect(result).toBeNull();
});
