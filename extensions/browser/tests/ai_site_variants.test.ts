import { afterEach, describe, expect, it } from 'vitest';
import { aiSession, aiSite, readAiPage } from '../src/ai_sites';
import { StableTurns } from '../src/ai_observer';

function read(url: string, html: string) {
  document.body.innerHTML = '<main>' + html + '</main>';
  return readAiPage(document, url);
}

afterEach(() => { document.body.replaceChildren(); });

const workbench = 'https://www.qianwen.com/chat/workbench';
const code = 'https://claude.ai/code/';
const gemini = 'https://gemini.google.com';
const pair = [{role: 'user', text: 'Question'}, {role: 'assistant', text: 'Answer'}];

describe('Chat variants use a conversation ID, never an agent, Gem or workspace ID', () => {
  it.each([
    [code + 'session_01DemoAlpha?from=cli&m=0', 'claude-web', 'session_01DemoAlpha'],
    [code + 'cse_01DemoBeta/', 'claude-web', 'cse_01DemoBeta'],
    [gemini + '/gem/gem-demo/thread-a', 'gemini-web', 'thread-a'],
    [gemini + '/u/2/gem/gem-demo/thread-b', 'gemini-web', 'thread-b'],
    [gemini + '/u/1/app/gem/gem-demo/thread-c/', 'gemini-web', 'thread-c'],
    [workbench + '?sessionId=fixture-a', 'qwen', 'fixture-a'],
    [workbench + '/fixture-b?conversation_id=fixture-b', 'qwen', 'fixture-b'],
    ['https://www.qianwen.com/qianwen/chat/workbench/fixture-c', 'qwen', 'fixture-c'],
    ['https://qianwen.com/qianwen/chat/workbench/?conversationId=fixture-d', 'qwen', 'fixture-d'],
  ])('keeps native identity for %s', (url, provider, id) => {
    expect(aiSite(url)).toBe(provider);
    expect(aiSession(url)).toBe(id);
  });

  it.each([
    code, code + 'settings', code + 'session_', code + 'session_bad/changes',
    code + 'cse_01Demo?mode=temporary_chat', code + 'session_01Demo#?shareId=test',
    code + 'session_01Demo#%2Fshare%2Ftest', code + 'session_01Demo#%zz',
    gemini + '/app/gem', gemini + '/app/gem/gem-demo', gemini + '/gem/gem-demo',
    gemini + '/u/2/gem/gem-demo/new', gemini + '/gem/new/thread', gemini + '/app/thread?type=anonymous',
    gemini + '/gem/gem-demo/thread?shareId=other', gemini + '/gem/gem-demo/thread/extra',
    workbench + '/fixture-a?session_id=fixture-b', workbench + '?sessionId=a&conversationId=a',
    workbench + '/phoneTask', workbench + '/phoneTask?sessionId=anything',
    workbench + '/file-preview', workbench + '?work_mode=cloud',
    'https://www.qianwen.com/chat/agents', 'https://www.qianwen.com/chat/my-space',
    'https://www.qianwen.com/chat/favorites', 'https://www.qianwen.com/chat/document-translation',
    'https://www.qianwen.com/chat?sessionId=ambiguous',
    'https://www.qianwen.com/qianwen/chat/workbench/',
  ])('excludes tool, landing, ambiguous, private or shared context on %s', url => {
    expect(aiSession(url)).toBeNull();
    expect(read(url, '<p data-message-role="user">Unattributed</p>')).toBeNull();
  });
});

describe('rendered messages on alternate layouts', () => {
  it('reads Claude Code questions and assistant replies, without tool output or the draft', () => {
    const html = '<div data-testid="transcript-rows">' +
      '<div data-testid="transcript-row" data-perf-row="human">' +
      '<div class="cds-user-message-body">Question</div></div>' +
      '<div data-testid="transcript-row"><div data-cds="AssistantMessage">' +
      '<div data-testid="assistant-message">Answer<div data-message-role="tool">Output</div></div>' +
      '<button>Copy</button></div></div><form data-testid="composer"><div data-testid="user-message">Draft</div></form></div>';
    const result = read(code + 'session_01DemoAlpha', html);
    expect(result?.turns).toEqual(pair);
    expect(result?.incomplete).toBe(false);
    expect(read(code + 'cse_01DemoBeta', html.replace('data-testid="assistant-message"', ''))?.turns).toEqual(pair);
  });

  it('recognizes Gemini model response wrappers once and keeps a changed Gem session separate', () => {
    const prompt = '<div class="query-text">Question</div>';
    const reply = '<structured-content-container class="model-response-text">Answer</structured-content-container>';
    const html = '<div class="conversation-container">' + prompt +
      '<model-response-content>' + reply + '</model-response-content></div>';
    const first = gemini + '/gem/one/example-a';
    const next = gemini + '/gem/one/example-b';
    const page = read(first, html);
    expect(page?.turns).toEqual(pair);
    expect(read(first, '<div class="conversation-container">' + prompt + reply + '</div>')?.turns).toEqual(pair);
    const stable = new StableTurns();
    stable.observe(page, first, 0);
    expect(stable.observe(page, first, 2000)[0].session).toBe('example-a');
    // New URL, old surface. The old turns must never be written under the new ID.
    expect(stable.observe(read(next, html), next, 4000)).toEqual([]);
    expect(stable.observe(read(next, html), next, 7000)).toEqual([]);
    const fresh = read(next, html.replace('Question', 'Next question'));
    stable.observe(fresh, next, 7100);
    expect(stable.observe(fresh, next, 9100)[0].session).toBe('example-b');
  });

  it('does not read the workbench preview, plan, inactive surface or switching pane', () => {
    const html = '<div data-surface-pane-active="false"><div data-message-role="user">Old</div></div>' +
      '<div data-session-switch-state="loading"><div class="userBubble-sample">Previous</div></div>' +
      '<div data-session-switch-state="ready"><div class="messageRow-demo"><div class="userQueryBlock-demo">' +
      '<div class="userBubble-demo"><div class="userBubbleSlate-demo">Question</div></div></div></div>' +
      '<div class="messageRow-demo"><div class="qk-markdown">Plan</div>' +
      '<div class="timelineFinalAnswer-demo"><div class="selectableAnswerContent-demo">' +
      '<div class="qk-markdown">Answer</div></div></div></div></div>' +
      '<div class="contentBox-demo"><div class="qk-markdown">Preview</div></div>';
    const page = read(workbench + '?sessionId=demo', html);
    expect(page?.turns).toEqual(pair);
    expect(page?.incomplete).toBe(false);
    expect(read(workbench + '/demo', '<div class="qk-markdown">Preview</div>')).toBeNull();
    expect(read(workbench + '/demo', html.replace('"ready"', '"switching"'))).toBeNull();
    expect(read(workbench + '/demo', html.replace('userBubble-demo', 'fallback'))?.turns).toEqual(pair);
  });

  it('requires an owning chat row for a nested Yuanbao prompt', () => {
    const url = 'https://yuanbao.tencent.com/chat/agent/example-thread';
    const bubble = '<div class="agent-chat__conv--human">Question</div>';
    expect(read(url, bubble)).toBeNull();
    const rows = '<div class="agent-chat__list__item">' + bubble + '</div>' +
      '<div class="agent-chat__list__item agent-chat__list__item--ai">Answer</div>';
    expect(read(url, rows)?.turns).toEqual(pair);
  });

  it('requires ready Qianwen surfaces with session metadata to agree with the URL', () => {
    const html = '<main data-surface-pane-active="false"><div class="userBubble-sample">Old</div></main>' +
      '<main data-session-switch-state="ready" data-session-id="active">' +
      '<div class="userBubble-demo">Question</div><div class="selectableAnswerContent-demo">Answer</div></main>';
    document.body.innerHTML = html;
    expect(readAiPage(document, workbench + '/active')?.turns).toEqual(pair);
    expect(readAiPage(document, workbench + '/other')).toBeNull();
    document.body.innerHTML = html.replace('id="active"', 'id=""');
    expect(readAiPage(document, workbench + '/active')).toBeNull();
  });
});
