import { afterEach, describe, expect, it } from 'vitest';
import { readAiPage } from '../src/ai_sites';
import { StableTurns } from '../src/ai_observer';
import { acceptsAiBatch } from '../src/ai_delivery';
import { DEFAULT_SETTINGS } from '../src/types';

const kimi = 'https://www.kimi.com/chat/fixture';
const qwen = 'https://www.qianwen.com/chat/fixture';
const prompt = 'k'.repeat(20);
const reply = '11111111-aaaa-bbbb-cccc-123456789abc';
const pair = 'a'.repeat(32) + '-Qwerty12';

function read(url: string, html: string) {
  document.body.innerHTML = '<main>' + html + '</main>';
  return readAiPage(document,url);
}
afterEach(() => {document.body.replaceChildren();});

function kimiRow(ask: boolean, key: string, html: string) {
  const role = ask ? 'user' : 'assistant';
  return '<div class="chat-content-item chat-content-item-' + role + '" data-archer-id="' + key + '"' +
    (ask ? ' data-conversation-turn-id="' + key + '"' : '') + '>' +
    '<div class="segment segment-' + role + '"><div class="segment-content-box">' + html + '</div></div></div>';
}
const user = kimiRow(true, prompt, '<div class="user-content"><div class="user-content__text">Ask</div></div>' +
  '<div class="segment-user-action-row">Edit</div>');
const answer = kimiRow(false, reply, '<div class="process-flow__header">Searching</div>' +
  '<div class="process-flow__entry is-step">Sources</div>' +
  '<div class="process-flow__entry is-body-text"><div class="markdown">Reply</div></div>' +
  '<div class="segment-assistant-actions"><img>Save</div>');
const question = '<div class="chat-question-card-wrap" data-chat-question-wrap="' + pair + '">' +
  '<div class="question-text-card">Ask</div></div>';
const final = '<div class="qk-markdown">Reply</div>';
function round(content = final) {
  return '<section data-session-switch-state="ready" data-session-id="fixture">' +
    '<div data-chat-list-key="' + pair + '" data-chat-list-index="0">' +
    '<div class="chat-round" data-chat="' + pair + '" data-chat-pos="1700000000000">' +
    question + '<div data-chat-answers-wrap="' + pair + '"><div class="answer-common-card">' +
    '<div class="thinkingContent-variant"><div class="qk-markdown">Trace</div></div>' +
    content + '</div><div class="recommend-query-wrap">Continue</div></div></div></div></section>';
}

describe('Kimi and Qianwen rendered rows', () => {
  it('separates IDs, source panels, user actions and stable body text', () => {
    expect(read(kimi,user+answer)?.turns).toEqual([
      {role:'user',text:'Ask',rendered_key:prompt},
      {role:'assistant',text:'Reply',rendered_key:reply},
    ]);
  });
  it('preserves prompts that have only a file without disclosing its name or icon', () => {
    const page = read(kimi,kimiRow(true,prompt,
      '<div class="attachment-list-file"><img>Private name</div>'));
    expect(page?.turns).toEqual([{role:'user',text:'[附件]',attachments:1,rendered_key:prompt}]);
    expect(page?.incomplete).toBe(true);
  });
  it('keeps interruption status outside the answer and preserves code without duplicate headers', () => {
    const page = read(kimi,user+kimiRow(false,reply,'<div class="segment-code-header">Copy</div>' +
      '<pre><code class="language-ts">const n = 2;</code></pre><div class="stop-tip-wrapper">Stopped</div>'));
    expect(page?.turns[1].text).toBe('```ts\nconst n = 2;\n```');
    expect(page?.incomplete).toBe(true);
  });
  it('checks the active sidebar link, prompt ID and session ownership', () => {
    const active = '<aside><div class="next-sidebar-history-item is-active">' +
      '<a class="next-sidebar-history-item__link" href="/chat/fixture?source=test"></a></div></aside>';
    expect(read(kimi,active+user)?.turns).toHaveLength(1);
    expect(read(kimi,active.replace('/fixture','/other')+user)).toBeNull();
    expect(read(kimi,user.replace(prompt,'b'.repeat(20)))).toBeNull();
    expect(read(kimi,user+user)).toBeNull();
    expect(read(kimi,'<div data-session-switch-state="ready" data-session-id="different">'+user+'</div>')).toBeNull();
  });
  it('attributes the round to separate roles, never using a round sort value as send time', () => {
    expect(read(qwen,round())?.turns).toEqual([
      {role:'user',text:'Ask',rendered_key:pair},
      {role:'assistant',text:'Reply',rendered_key:pair},
    ]);
    expect(read(qwen,round(final+final))).toBeNull();
    expect(read(qwen,round().replace('index="0"', 'index="3"'))?.incomplete).toBe(true);
    expect(read(qwen,round().replace('id="fixture"', 'id="old"'))).toBeNull();
    expect(read(qwen,round().replace(pair,'b'.repeat(32)+'-Qwerty12'))).toBeNull();
    expect(read(qwen,round().replace('ready','switching'))).toBeNull();
  });
  it('does not infer an answer from reasoning alone', () => {
    const page = read(qwen,round(''));
    expect(page?.turns).toEqual([{role:'user', text:'Ask',rendered_key:pair}]);
    expect(page?.incomplete).toBe(true);
  });
  it.each([
    [kimi,kimiRow(true,prompt,'<div class="segment-assistant">Other</div>')],
    [kimi,kimiRow(false,reply,'<div class="segment-user">Other</div>')],
    [qwen,'<div class="questionItem-x"><div class="answerItem-y">Other</div></div>'],
  ])('rejects role conflicts at %s', (url,html) => {expect(read(url,html)).toBeNull();});
  it('suppresses stale fragments and accepts an identical prompt with a fresh key on the new route', () => {
    const stable=new StableTurns(), first=read(kimi,user+answer);
    stable.observe(first,kimi,0);
    expect(stable.observe(first,kimi,2000)[0].turns).toHaveLength(2);
    const next=kimi+'-next', previous=read(next,user);
    stable.observe(previous,next,2500);
    expect(stable.observe(previous,next,4500)).toEqual([]);
    const current=read(next,user.replaceAll(prompt,'p'.repeat(20)));
    stable.observe(current,next,5000);
    expect(stable.observe(current,next,7000)[0].turns[0].text).toBe('Ask');
    expect(stable.observe(current,next,9000)).toEqual([]);
  });
  it('does not send rendered keys as native IDs, pairs or positions', () => {
    const stable = new StableTurns(), doc = read(qwen,round());
    stable.observe(doc,qwen,0);
    const batch = stable.observe(doc,qwen,2000)[0];
    const cfg = {...DEFAULT_SETTINGS,aiSites:['qwen']};
    const sender = {url:qwen,frameId:0,tab:{id:1,incognito:false,url:qwen} as chrome.tabs.Tab};
    expect(acceptsAiBatch(batch,sender,cfg)).toBe(true);
    for (const patch of [{id:'test'},{pair:'a'.repeat(16)},{rendered_index:0},{rendered_key:reply}]) {
      expect(acceptsAiBatch({...batch,turns:[{...batch.turns[0],...patch}]},sender,cfg)).toBe(false);
    }
  });
});
