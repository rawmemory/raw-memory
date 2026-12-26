import { beforeEach, describe, expect, it } from 'vitest';
import { AI_HOSTS, aiSession, aiSite, readAiPage } from '../src/ai_sites';
import { AI_TURN_LIMIT } from '../src/ai_markdown';

const page = 'https://chatgpt.com/c/example-session';
const prompt = '<article data-message-author-role="user">Question</article>';
const answer = '<article data-message-author-role="assistant">Reply</article>';
const messages = (body: string, url = page) => {
  document.body.innerHTML = '<main>' + body + '</main>';
  return readAiPage(document, url);
};

beforeEach(() => {
  document.head.innerHTML = '<title>A short topic</title>';
  document.body.innerHTML = '';
});

describe('web AI origins and session boundaries', () => {
  it('recognizes excluded pages without assigning them to a chat', () => {
    expect(Object.keys(AI_HOSTS)).toHaveLength(8);
    for (const [provider, hosts] of Object.entries(AI_HOSTS)) {
      for (const host of hosts) {
        const address = 'https://' + host;
        expect(aiSite(address)).toBe(provider);
        expect(aiSite(address + '/share/example')).toBe(provider);
        expect(aiSession(address)).toBeNull();
        expect(aiSite(address + '.example.org')).toBeNull();
      }
    }
  });

  it.each([
    'not a URL', 'file:///c/sample', 'http://chatgpt.com/c/sample', 'https://chatgpt.com:8443/c/sample',
    'https://ignored@chatgpt.com/c/sample', 'https://chat.openai.com.au/c/sample',
    'https://chatgpt.com/share/sample', 'https://chatgpt.com/c/example?temporary-chat=true',
    'https://chatgpt.com/c/example?share_id=foo', 'https://chatgpt.com/c/example#temporary',
    'https://chatgpt.com/c/one%2Ftwo', 'https://chatgpt.com/g/g-id', 'https://chatgpt.com/c/',
    'https://claude.ai/chat/new', 'https://claude.ai/share/chat-id', 'https://claude.ai/project/proj-id',
    'https://gemini.google.com/share/one', 'https://chat.deepseek.com/share/one',
    'https://kimi.com/chat/history', 'https://www.doubao.com/chat/new',
    'https://yuanbao.tencent.com/chat/agent-only', 'https://yuanbao.tencent.com/chat/share/example',
    'https://www.qianwen.com/chat/workbench', 'https://www.qianwen.com/chat/workbench?sessionId=a&sessionId=b',
  ])('ignores non-conversation and ambiguous routes at %s', url => {
    expect(aiSession(url)).toBeNull();
    expect(messages(prompt, url)).toBeNull();
  });

  it.each([
    'https://chatgpt.com/g/g-sample-docs/c/example-session?utm_source=sample',
    'https://chat.openai.com/c/example-session/',
    'https://gemini.google.com/u/1/app/example-session',
    'https://chat.qwen.ai/c/example-session', 'https://www.qianwen.com/quarkchat/example-session',
    'https://www.qianwen.com/chat/workbench/example-session',
    'https://www.qianwen.com/chat/workbench?sessionId=example-session',
  ])('keeps the native session key on %s', url => {
    expect(aiSession(url)).toBe('example-session');
  });

  it('ignores temporary chat controls, blank pages and redirects', () => {
    expect(messages('<div data-temporary-chat="true"></div>' + prompt)).toBeNull();
    expect(messages('<nav>' + prompt + '</nav>')).toBeNull();
    expect(messages('<article>No role metadata</article>')).toBeNull();
    expect(messages(prompt)).not.toBeNull();
    Object.defineProperty(document, 'URL', {value: 'https://chatgpt.com/c/another', configurable: true});
    try { expect(readAiPage(document, page)).toBeNull(); }
    finally { Reflect.deleteProperty(document, 'URL'); }
  });
});

describe('site adapters', () => {
  const transcript = '<div data-virtualized-turn><div data-talvt-turn-state="complete">' +
    '<h4 data-conversation-role="user">Prompt heading</h4>' +
    '<div data-accepted-prompt-id="accepted-1"><div><div data-user-message-bubble="true">Prompt</div></div></div>' +
    '<div data-chatgpt-assistant-response><div data-response-body="other">Internal</div></div>' +
    '<div data-chatgpt-assistant-response data-final-response>' +
    '<h4 data-conversation-role="assistant">Reply heading</h4>' +
    '<div data-response-body="final-1"><p>Reply</p></div><button>Copy</button></div></div></div>';

  it('reads only the accepted prompt and final ChatGPT body in a virtualized transcript', () => {
    expect(messages(transcript)).toMatchObject({
      incomplete: true,
      turns: [{role:'user', id:'accepted-1', text:'Prompt'}, {role:'assistant', id:'final-1', text:'Reply'}],
    });
    expect(messages(transcript, 'https://gemini.google.com/app/fixture')).toBeNull();
    expect(messages('<form>' + transcript + '</form>')).toBeNull();
    expect(messages(transcript.replace('complete', 'streaming'))?.turns[1].pending).toBe(true);
  });

  it('ignores cached pages and waits out ambiguous transitions between threads', () => {
    document.body.innerHTML = '<div style="display:none"><main>' + prompt + answer + '</main></div>' +
      '<main><div role="main">' + transcript + '</div></main>';
    expect(readAiPage(document, page)?.turns.map(t => t.id)).toEqual(['accepted-1', 'final-1']);
    document.body.firstElementChild!.removeAttribute('style');
    expect(readAiPage(document, page)).toBeNull();
    document.querySelectorAll('main').forEach(el => { el.hidden = true; });
    expect(readAiPage(document, page)).toBeNull();
  });

  it('waits for stable native IDs instead of sending provisional copies', () => {
    expect(messages(transcript.replace('accepted-1', '').replace('final-1', ''))).toBeNull();
    expect(messages(transcript.replace('final-1', 'bad id'))?.turns).toEqual([
      {role:'user', id:'accepted-1', text:'Prompt'},
    ]);
    expect(messages(transcript.replace('data-final-response', ''))?.turns).toHaveLength(1);
  });

  it('reads only the rendered Gemini prompt and excludes both announcer headings', () => {
    const pair = '<user-query><user-query-content><div class="query-text">' +
      '<h5 class="cdk-visually-hidden screen-reader-user-query-label">You said Example prompt</h5>' +
      '<p class="query-text-line" aria-hidden="true">Example prompt</p>' +
      '<p class="query-text-line" aria-hidden="true" style="display:none">Hidden</p>' +
      '<span aria-hidden="true">Hidden</span></div></user-query-content></user-query>' +
      '<model-response><h6 class="screen-reader-model-response-label">Gemini said</h6>' +
      '<message-content>Example reply</message-content></model-response>';
    expect(messages(pair, 'https://gemini.google.com/app/fixture')?.turns).toEqual([
      {role:'user', text:'Example prompt'}, {role:'assistant', text:'Example reply'},
    ]);
    expect(messages('<article data-message-author-role="user">Safe' + pair.split('<model-response>')[0] +
      '</article>')?.turns[0].text).toBe('Safe');
  });

  it.each([
    ['chatgpt', page, prompt, answer],
    ['claude-web', 'https://claude.ai/chat/example-session',
      '<div data-testid="transcript-row"><div data-testid="user-message">Question</div></div>',
      '<div data-testid="assistant-message"><p class="font-claude-message">Reply</p></div>'],
    ['gemini-web', 'https://gemini.google.com/app/example-session',
      '<user-query><user-query-content>Question</user-query-content></user-query>',
      '<model-response><message-content>Reply</message-content></model-response>'],
    ['deepseek-web', 'https://chat.deepseek.com/a/chat/s/example-session',
      '<div class="ds-message d29f3d7d">Question</div>',
      '<div class="ds-message"><div class="ds-think-content">Filtered</div><div class="ds-markdown ds-assistant-message-main-content">Reply</div></div>'],
    ['doubao', 'https://www.doubao.com/chat/example-session',
      '<div data-testid="send_message"><div data-testid="message_content" class="justify-end">Question</div></div>',
      '<div data-testid="receive_message"><div data-testid="message_content"><div class="flow-markdown-body">Reply</div></div></div>'],
    ['kimi', 'https://www.kimi.com/chat/example-session',
      '<div class="chat-content-item chat-content-item-user"><div class="user-content">Question</div></div>',
      '<div class="chat-content-item"><div class="markdown">Reply</div></div>'],
    ['qwen', 'https://www.qianwen.com/chat/example-session',
      '<div class="questionItem-variant"><span>Question</span></div>',
      '<div class="answerItem-variant"><div class="qk-markdown">Reply</div></div>'],
    ['qwen', 'https://chat.qwen.ai/c/example-session',
      '<div class="qwen-chat-message-user">Question</div>',
      '<div class="qwen-chat-message-assistant"><div class="qwen-markdown">Reply</div></div>'],
    ['yuanbao', 'https://yuanbao.tencent.com/chat/agent/example-session',
      '<div class="agent-chat__list__item--human">Question</div>',
      '<div class="agent-chat__list__item--ai">Reply</div>'],
  ])('preserves exactly one visible authored pair on %s', (provider, url, user, assistant) => {
    expect(messages(user + assistant, url)).toEqual({
      provider, session: 'example-session', title: 'A short topic',
      turns: [{ role: 'user', text: 'Question' }, { role: 'assistant', text: 'Reply' }],
      incomplete: false,
    });
  });

  it('preserves repeated text and native IDs, not a guessed timestamp or an alternating role', () => {
    const data = messages(
      '<section data-message-id="first" data-created-at="1700000000">' + prompt + '</section>' +
      '<article data-message-author-role="user" data-message-id="second" data-timestamp="invalid">Question</article>' +
      '<article data-message-author-role="assistant" data-message-id="third">' +
      '<time datetime="2024-01-01T00:00:00Z">Yesterday</time>Reply</article>' +
      '<article data-message-author-role="assistant" data-message-id="third">Duplicate</article>');
    expect(data?.turns).toEqual([
      { role: 'user', id: 'first', text: 'Question', at: 1700000000000, time_source: 'dom' },
      { role: 'user', id: 'second', text: 'Question' },
      { role: 'assistant', id: 'third', text: 'Reply', at: 1704067200000, time_source: 'dom' },
    ]);
    expect(data?.incomplete).toBe(true);
  });

  it('does not commit streaming text as final, then accepts the completed message', () => {
    const partial = prompt + '<article data-message-author-role="assistant" data-message-id="a" data-is-streaming="true">Wri</article>';
    expect(messages(partial)?.turns.at(-1)?.pending).toBe(true);
    expect(messages(prompt + answer + '<button data-testid="stop-button">Stop</button>')?.turns.at(-1)?.pending).toBe(true);
    const final = messages(partial.replace('true', 'false').replace('Wri', 'Written'));
    expect(final?.turns.at(-1)).toEqual({ role: 'assistant', text: 'Written', id: 'a' });
    expect(final?.incomplete).toBe(false);
    expect(messages(answer)?.incomplete).toBe(true);
    expect(messages('<section data-virtualized="true">' + prompt + answer + '</section>')?.incomplete).toBe(true);
  });

  it('ignores a hidden streaming indicator but sees a live stop control inside the composer', () => {
    const pair = prompt + '<article data-message-author-role="assistant">Reply<span hidden aria-busy="true"></span></article>';
    const stop = '<form><button aria-label="停止生成">Stop</button></form>';
    expect(messages(pair + '<div hidden>' + stop + '</div>')?.turns.at(-1)?.pending).toBeUndefined();
    expect(messages(pair + stop)?.turns.at(-1)?.pending).toBe(true);
  });

  it('never attributes one container ID or time to multiple turns', () => {
    const data = messages('<section data-message-id="shared" data-created-at="1700000000">'
      + prompt + answer + '</section>');
    expect(data?.turns).toEqual([{ role: 'user', text: 'Question' }, { role: 'assistant', text: 'Reply' }]);
  });

  it('marks an unclassified row as missing and skips mixed authors', () => {
    const unknown = '<div data-testid="conversation-turn-2">Unlabelled</div>';
    const mixed = '<div data-message-author-role="assistant">' + prompt + '</div>';
    expect(messages(prompt + unknown)?.incomplete).toBe(true);
    const data = messages(prompt + mixed);
    expect(data?.incomplete).toBe(true);
    expect(data?.turns).toEqual([{ role: 'user', text: 'Question' }]);
  });
});

describe('rendered text only', () => {
  it('keeps fenced code, formula source, prompt line breaks and tables', () => {
    const data = messages(
      '<div data-message-author-role="user"><div class="whitespace-pre-wrap">One\nTwo</div></div>' +
      '<div data-message-author-role="assistant"><p>Formula <span class="katex"><math>' +
      '<annotation encoding="application/x-tex">x^2</annotation></math><span>Duplicate</span></span></p>' +
      '<pre><button>Copy</button><code class="language-ts">let n = 1;\n  n++;</code></pre>' +
      '<table><tr><th>A</th><th>B</th></tr><tr><td>4</td><td>5</td></tr></table></div>');
    expect(data?.turns[0].text).toBe('One\nTwo');
    const text = data?.turns[1].text;
    expect(text).toContain('$x^2$');
    expect(text).toContain('```ts\nlet n = 1;\n  n++;\n```');
    expect(text).toContain('| A | B |\n| --- | --- |\n| 4 | 5 |');
    expect(text).not.toMatch(/Copy|Duplicate/);
  });

  it('excludes sidebar, forms, scripts, editable regions, CSS-hidden content and controls', () => {
    document.head.innerHTML += '<style>.private {visibility:hidden}</style>';
    const data = messages(
      '<nav>' + prompt + '</nav><aside>' + answer + '</aside>' +
      '<div data-message-author-role="user"><p>Final prompt</p>' +
      '<div contenteditable>Unsaved draft</div><form>Form text</form><div data-private>Private</div>' +
      '<div class="private">Hidden</div><script>notExecuted()</script><div aria-hidden="true">Secret</div>' +
      '<button>Control</button><textarea>Input</textarea><div role="menu">Menu</div></div>' +
      '<div data-message-author-role="assistant" style="display:none">Invisible branch</div>' +
      '<div class="private">' + answer + '</div>');
    expect(data?.turns).toEqual([{ role: 'user', text: 'Final prompt' }]);
  });

  it('does not read inline credentials, links to signed downloads or image data', () => {
    document.title = 'password=sample_title_value';
    const data = messages(
      '<div data-message-author-role="user">Pass password=sample_turn_value ' +
      '<a href="https://docs.example.org/guide?token=sample_link_value">Guide</a>' +
      '<img src="https://media.example.org/asset" alt="sample_image_value">' +
      '<div data-attachment-id="sample_file_id">sample_attachment_name</div></div>');
    expect(data?.turns[0].attachments).toBe(2);
    expect(data?.turns[0].text).toContain('[Guide](https://docs.example.org/guide)');
    expect(JSON.stringify(data)).not.toMatch(/sample_|media\.example/);
    expect(data?.incomplete).toBe(true);
  });

  it('marks attachments without text and long replies as incomplete', () => {
    const data = messages(prompt + '<div data-message-author-role="user"><canvas></canvas></div>'
      + '<div data-message-author-role="assistant">' + 'x'.repeat(AI_TURN_LIMIT + 10) + '</div>');
    expect(data?.turns).toHaveLength(2);
    expect(data?.turns[1].text).toHaveLength(AI_TURN_LIMIT);
    expect(data?.turns[1].truncated).toBe(true);
    expect(data?.incomplete).toBe(true);
  });

  it('keeps private MathML and unpublished edits out of rendered text', () => {
    const data = messages('<article data-message-author-role="user">Published' +
      '<div class="katex"><div data-sensitive><annotation encoding="application/x-tex">Private</annotation></div></div>' +
      '<div data-message-role="tool">Payload</div></article>');
    expect(data?.turns).toEqual([{ role: 'user', text: 'Published' }]);
  });

  it('never splits an emoji at the turn or title limit', () => {
    document.title = 'x'.repeat(239) + '😀';
    const data = messages('<div data-message-author-role="user">' + 'x'.repeat(AI_TURN_LIMIT - 1) + '😀</div>');
    expect(data?.title).toHaveLength(239);
    expect(data?.turns[0].text).toHaveLength(AI_TURN_LIMIT - 1);
    expect(data?.turns[0].truncated).toBe(true);
  });
});

describe('corroborated chat surfaces', () => {
  it('reads only the transcript of a matching Claude column alongside navigation', () => {
    const html='<main><div data-testid="user-message">Other</div></main>' +
      '<main data-testid="chat-column" data-conv-id="demo">' +
      '<div data-testid="transcript-list"><div data-testid="user-message">Hello</div></div></main>';
    document.body.innerHTML=html;
    expect(readAiPage(document,'https://claude.ai/chat/demo')?.turns.map(t=>t.text)).toEqual(['Hello']);
    expect(readAiPage(document,'https://claude.ai/chat/next')).toBeNull();
    document.body.innerHTML=html+html;
    expect(readAiPage(document,'https://claude.ai/chat/demo')).toBeNull();
  });

  it('keeps native inner IDs and an explicit gap for an image-only question', () => {
    const data=messages('<div data-testid="send_message"><div><div data-testid="message_content" data-message-id="first">' +
      '<img src="" alt="unavailable"></div></div></div>' +
      '<div data-testid="receive_message"><div data-testid="message_content" data-message-id="second">Result</div></div>',
      'https://www.doubao.com/chat/example');
    expect(data?.turns).toEqual([{role:'user',text:'[图片 1]',attachments:1,id:'first'},
      {role:'assistant',text:'Result',id:'second'}]);
    expect(data?.incomplete).toBe(true);
  });

  it('does not use a pair anchor as a native Gemini message ID', () => {
    const data=messages('<infinite-scroller><div id="123456abcdef1234"><user-query>Again</user-query>' +
      '<model-response>Sure</model-response></div></infinite-scroller>','https://gemini.google.com/app/example');
    expect(data?.turns.map(t=>[t.role,t.pair,t.id])).toEqual([
      ['user','123456abcdef1234',undefined],['assistant','123456abcdef1234',undefined]]);
  });
});
