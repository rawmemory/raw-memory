// @vitest-environment jsdom
// @vitest-environment-options {"url":"https://www.doubao.com/chat/fixture"}
import { describe, it, expect, vi } from 'vitest';
import { readAiPage } from '../src/ai_sites';
import { doubaoOrder, messageTimes, sidebarRevisions } from '../src/ai_metadata';
import '../src/ai_metadata_main';

const when = 1700000000000;
function mount() {
  document.body.innerHTML = '<main><div data-testid="send_message"><div data-testid="message_content" ' +
    'data-message-id="101">Prompt</div></div><div data-testid="receive_message">' +
    '<div data-testid="message_content" data-message-id="102">Answer</div></div></main>';
  return [...document.querySelectorAll('[data-message-id]')].map((el,i) => {
    const message = {message_id:String(101+i),conversation_id:'fixture',user_type:i+1,
      create_time:String(when/1000+10*i),update_time:String(when/1000+80)};
    const root = {tag:3};
    const fiber = {return:root,stateNode:el,memoizedProps:{message}};
    Object.assign(root,{stateNode:{current:root},child:fiber});
    Object.assign(el,{'__reactFiber$fixture':fiber});
    return {message,el};
  });
}

describe('Doubao rendered creation times and deferred image labels',()=>{
  it('annotates only the current row with role, message and conversation evidence',()=>{
    const [a,b] = mount();
    expect(readAiPage(document,document.URL,'history-window')?.turns).toEqual([
      {role:'user',text:'Prompt',id:'101',at:when,time_source:'rendered'},
      {role:'assistant',text:'Answer',id:'102',at:when+10000,time_source:'rendered'},
    ]);
    expect(sidebarRevisions(document).size).toBe(0);
    a.message.user_type=2;
    b.message.conversation_id='other';
    expect(messageTimes(document).size).toBe(0);
    a.message.user_type=1;
    a.message.message_id='999';
    expect(messageTimes(document).size).toBe(0);
  });
  it('rejects unbound times, getters and future dates without using update_time',()=>{
    const [a,b] = mount();
    const getter = vi.fn(()=>String(when/1000));
    Object.defineProperty(a.message,'create_time',{get:getter});
    b.message.create_time='9999999999';
    expect(messageTimes(document).size).toBe(0);
    expect(getter).not.toHaveBeenCalled();
  });
  it('retains explicit disagreement and does not promote a nearby clock',()=>{
    mount();
    document.querySelector('[data-testid=send_message]')!.setAttribute('data-timestamp',String(when-1001));
    document.querySelector('[data-testid=receive_message]')!.setAttribute('data-timestamp',String(when+11000));
    const page = readAiPage(document,document.URL)!;
    expect(page.turns[0]).toEqual({role:'user',text:'Prompt',id:'101',time_conflict:true});
    expect(page.turns[1]).toMatchObject({at:when+11000,time_source:'dom'});
  });
  it('keeps authored prose and media stable when carousel titles appear late',()=>{
    const [,b] = mount();
    b.el.innerHTML += '<div class="carousel-item"><img><div class="caption-fixture"></div></div>' +
      '<div class="caption-title-prose">Details</div>';
    const read=()=>readAiPage(document,document.URL)!.turns[1];
    const before=read();
    b.el.querySelector('.caption-fixture')!.innerHTML='<div class="caption-title-card">Gallery label</div>';
    expect(read()).toEqual(before);
    expect(before.attachments).toBe(1);
    expect(before.text).toContain('Details');
  });
});

it('returns numeric positions for mounted messages, excluding separators and rejecting ambiguous lists',()=>{
  const [a,b] = mount();
  const block = (messageId: string) => ({
    type:'block',conversationId:'fixture',data:[{messageId,isLocalMessage:false}],
  });
  const list = [block('100'),block('101'),{type:'separator'},block('102')];
  const parent = {dataList:list,enableLoadMore:false};
  for (const row of [a,b]) {
    const host = Object.getOwnPropertyDescriptor(row.el,'__reactFiber$fixture')!.value;
    const root = host.return;
    root.child = host.return = {return:root,child:host,memoizedProps:parent};
  }
  expect(doubaoOrder(document)).toEqual({total:3,positions:new Map([['101',1],['102',2]])});
  list.push(block('101'));
  expect(doubaoOrder(document)).toBeUndefined();
  list.pop();
  list[0] = {...block('100'),conversationId:'other'};
  expect(doubaoOrder(document)).toBeUndefined();
  list[0] = {type:'block',conversationId:'fixture',data:[{messageId:'100',isLocalMessage:true}]};
  expect(doubaoOrder(document)).toBeUndefined();
});

it('expands nested answer groups only with a complete ordered list and uses child clocks',()=>{
  const [a,b]=mount();
  const item=(messageId:string)=>({type:'block',conversationId:'fixture',data:[{messageId,isLocalMessage:false}]});
  const parent={dataList:[item('101'),item('200')],enableLoadMore:false};
  const group={...b.message,content_type:67,message_id:'200',create_time:'1700000007'};
  const child=b.el.parentElement!.cloneNode(true) as Element;
  const third=child.querySelector('[data-message-id]')!;
  third.setAttribute('data-message-id','103');
  for (const row of [a,b]) {
    const wrap=document.createElement('section');
    wrap.className='v_list_row';
    row.el.parentElement!.before(wrap);
    wrap.append(row.el.parentElement!);
    if (row===b) wrap.append(child);
  }
  const root={tag:3};
  const owner={return:root,memoizedProps:parent};
  const host=(el:Element, message:object, parent:object)=>({stateNode:el,return:parent,memoizedProps:{message}});
  const first=host(a.el,a.message,owner);
  const nested={return:owner,memoizedProps:{message:group}};
  const second=host(b.el,b.message,nested);
  const last=host(third,{...b.message,message_id:'103',create_time:'1700000013'},nested);
  Object.assign(root,{stateNode:{current:root},child:owner});
  Object.assign(owner,{child:first});
  Object.assign(first,{sibling:nested});
  Object.assign(nested,{child:second});
  Object.assign(second,{sibling:last});
  for (const row of [first,second,last]) Object.assign(row.stateNode,{'__reactFiber$fixture':row});
  expect(doubaoOrder(document)).toEqual({total:3,positions:new Map([['101',0],['102',1],['103',2]])});
  expect([...messageTimes(document).values()]).toEqual([when,when+10000,when+13000]);
  parent.dataList.push(item('999'));
  expect(doubaoOrder(document)).toBeUndefined();
});

it('retains historical text around an empty loading card, without releasing a streaming answer',()=>{
  const [,b]=mount();
  b.el.innerHTML='<p data-testid="message_text_content">Start</p>'+
    '<div class="v-list-force-render" aria-busy="true"><div class="loadingCard-test"></div></div>'+
    '<p data-testid="message_text_content">End</p>';
  expect(readAiPage(document,document.URL)?.turns[1].pending).toBe(true);
  const page=readAiPage(document,document.URL,'history-window')!;
  expect(page.incomplete).toBe(true);
  expect(page.turns[1].pending).toBeUndefined();
  expect(page.turns[1].text).toMatch(/Start\s+End/);
  b.el.setAttribute('data-is-streaming','true');
  expect(readAiPage(document,document.URL,'history-window')?.turns[1].pending).toBe(true);
});
