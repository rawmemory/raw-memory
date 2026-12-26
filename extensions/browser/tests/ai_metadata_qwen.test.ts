// @vitest-environment jsdom
// @vitest-environment-options {"url":"https://www.qianwen.com/chat/fixture"}
import { describe, it, expect } from 'vitest';
import { readAiPage } from '../src/ai_sites';
import { messageTimes } from '../src/ai_metadata';
import '../src/ai_metadata_main';

const when=1700000000000, reqId='a'.repeat(32), id=reqId+'-bbbbbbbb';
function mount() {
  document.body.innerHTML = '<main data-session-switch-state="ready" data-session-id="fixture"><div data-chat-list-key="'+id+'">' +
    '<div class="chat-round" data-chat="'+id+'" data-chat-pos="'+when+'">' +
    '<div data-chat-question-wrap="'+id+'">Prompt</div><div data-chat-answers-wrap="'+id+'">' +
    '<div class="answer-common-card"><div class="qk-markdown">Answer</div></div></div></div></div></main>';
  const el = document.querySelector('[data-chat-answers-wrap]')!;
  const answer={reqId,createTime:when};
  const question={id,currentAnswerIndex:1,temporary:false,answers:[{reqId:'b'.repeat(32),createTime:when-1000},answer]};
  const chat={id,currentQuestionIndex:0,questions:[question]};
  const root={tag:3};
  const fiber={return:root,stateNode:el,memoizedProps:{chat}};
  Object.assign(root,{child:fiber,stateNode:{current:root}});
  Object.assign(el,{'__reactFiber$fixture':fiber});
  return {answer,question,chat};
}

describe('Qianwen selected answer',()=>{
  it('never copies its time to the question or a different answer',()=>{
    const {question}=mount();
    const turns=readAiPage(document,document.URL)!.turns;
    expect(turns[0].at).toBeUndefined();
    expect(turns[1]).toMatchObject({at:when,time_source:'rendered'});
    question.currentAnswerIndex=0;
    expect(messageTimes(document).size).toBe(0);
  });
  it('rejects a stale route, position, selection and private question',()=>{
    const {answer,question,chat}=mount();
    question.temporary=true;
    expect(messageTimes(document).size).toBe(0);
    question.temporary=false;
    chat.currentQuestionIndex=-1;
    expect(messageTimes(document).size).toBe(0);
    chat.currentQuestionIndex=0;
    answer.createTime++;
    expect(messageTimes(document).size).toBe(0);
    answer.createTime--;
    document.querySelector('main')!.dataset.sessionId='another';
    expect(messageTimes(document).size).toBe(0);
  });
});
