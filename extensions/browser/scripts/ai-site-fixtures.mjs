/** Synthetic conversations for the same DOM → worker → local-store check on every adapter.
 * Supply an offline raster wider and taller than 24 px. No external resources. */
export function siteFixtures(png) {
  if (typeof png !== 'string' || !/^[A-Za-z0-9+/]+={0,2}$/.test(png)) throw Error('Expected base64 PNG');
  const question = 'Synthetic prompt';
  const answer = '<p>Synthetic answer</p>' +
    '<table><thead><tr><th>A</th><th>B</th></tr></thead><tbody><tr><td>2</td><td>3</td></tr></tbody></table>' +
    '<pre><button>Excluded control</button><code class="language-ts">let n = 1;\n  n++;</code></pre>' +
    '<span class="katex"><math><annotation encoding="application/x-tex">x^2</annotation></math>' +
    '<span aria-hidden="true">Excluded duplicate</span></span>' +
    '<p><img src="data:image/png;base64,' + png + '" alt="Excluded label"></p>';
  const q = 'data-message-id="fixture-q" data-created-at="1700000000000"';
  const a = 'data-message-id="fixture-a" data-created-at="1700000001000"';
  function site(provider, base, body) {
    return {
      provider, url: base + 'fixture-session',
      html: '<!doctype html><html><head><meta charset="utf-8"><title>Fixture ' + provider +
        '</title></head><body><main>' + body + '</main></body></html>',
    };
  }

  // Use adapter-specific role evidence. A generic data-message-role on every
  // bubble would still pass even if the native selector stopped working.
  return [
    site('chatgpt', 'https://chatgpt.com/c/',
      '<div data-talvt-turn-state="complete"><div data-accepted-prompt-id="fixture-q">' +
      '<div data-user-message-bubble="true" data-created-at="1700000000000">' + question + '</div></div>' +
      '<div data-chatgpt-assistant-response data-final-response>' +
      '<div data-response-body="fixture-a" data-created-at="1700000001000">' + answer + '</div></div></div>'),
    site('claude-web', 'https://claude.ai/chat/',
      '<div data-testid="transcript-row"><div data-testid="user-message" ' + q + '>' + question + '</div></div>' +
      '<div data-testid="transcript-row"><div data-testid="assistant-message" ' + a + '>' + answer + '</div></div>'),
    site('gemini-web', 'https://gemini.google.com/app/',
      '<user-query ' + q + '><user-query-content><div class="query-text">' +
      '<span class="screen-reader-user-query-label">Excluded heading</span>' +
      '<p class="query-text-line" aria-hidden="true">' + question + '</p></div></user-query-content></user-query>' +
      '<model-response ' + a + '><message-content>' + answer + '</message-content></model-response>'),
    site('deepseek-web', 'https://chat.deepseek.com/a/chat/s/',
      '<div class="ds-message d29f3d7d" ' + q + '>' + question + '</div>' +
      '<div class="ds-message"><div class="ds-think-content">Excluded reasoning</div>' +
      '<div class="ds-assistant-message-main-content" ' + a + '>' + answer + '</div></div>'),
    site('doubao', 'https://www.doubao.com/chat/',
      '<div data-testid="send_message" ' + q + '><div data-testid="message_content">' + question + '</div></div>' +
      '<div data-testid="receive_message" ' + a + '><div data-testid="message_content">' + answer + '</div></div>'),
    site('kimi', 'https://www.kimi.com/chat/',
      '<div class="chat-content-item chat-content-item-user" ' + q + '>' + question + '</div>' +
      '<div class="chat-content-item"><div class="segment-assistant" ' + a + '>' + answer + '</div></div>'),
    site('qwen', 'https://chat.qwen.ai/c/',
      '<div class="qwen-chat-message qwen-chat-message-user" ' + q + '>' + question + '</div>' +
      '<div class="qwen-chat-message qwen-chat-message-assistant" ' + a + '>' + answer + '</div>'),
    site('yuanbao', 'https://yuanbao.tencent.com/chat/assistant/',
      '<div class="agent-chat__list__item agent-chat__list__item--human" ' + q + '>' + question + '</div>' +
      '<div class="agent-chat__list__item agent-chat__list__item--ai" ' + a + '>' + answer + '</div>'),
  ];
}
