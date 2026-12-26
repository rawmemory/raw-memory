import {beforeEach,afterEach,it,expect,vi} from 'vitest';
import {bindSidebar,discoverSidebar,sidebarPath} from '../src/ai_backfill_list';
import {backfillSite,backfillPath} from '../src/ai_backfill';
import {validJob,validListing} from '../src/ai_history';
import {historyBatches} from '../src/ai_history_sync';

const anchor='/chat/first-conversation';
const next='/chat/second-conversation';
const item=(path:string)=>'<div class="next-sidebar-history-item">'+
  '<a class="next-sidebar-history-item__link" href="'+path+'">Example</a></div>';
function aside(path:string) {
  return '<aside class="next-sidebar-history-list">'+item(path)+'</aside>';
}
beforeEach(async()=>{
  if(!crypto.subtle)vi.stubGlobal('crypto',(await vi.importActual<{webcrypto:Crypto}>('node:crypto')).webcrypto);
  document.body.innerHTML='<div class="user-profile-trigger"><img class="user-avatar" src="https://example.org/default.png?s=1"></div>'+aside(anchor);
  vi.useFakeTimers({toFake:['Date']});
});
afterEach(()=>{vi.useRealTimers();vi.unstubAllGlobals();document.body.innerHTML='';});

it.each([
 'https://www.kimi.com/chat/secretkey?private=1','https://www.kimi.com/chat/secretkey#temp',
 'http://www.kimi.com/chat/secretkey','https://user@www.kimi.com/chat/secretkey',
 'https://www.kimi.com.example.org/chat/secretkey','https://www.qianwen.com/chat/workbench',
 'https://chat.deepseek.com/share/12345678','https://claude.ai/code/session_1234',
 'https://gemini.google.com/u/3/app/12345678','https://yuanbao.tencent.com/chat/public/1234567890',
 'https://www.doubao.com/chat/workbench',
])('excludes non-thread routes and aliases %s',raw=>{
  expect(backfillSite(raw)).toBeNull();
});

it('accepts only exact per-site routes in checkpoints and listings',()=>{
  const job={version:1,phase:'reading',reason:'',automatic:false,scope:'a'.repeat(64),
    site:'kimi',anchor,base:'http://localhost:8765',updatedAt:1,listing:false,scanned:true,
    entries:[{path:anchor,pending:true}]};
  expect(validJob(job,'kimi')).toBe(true);
  expect(validJob(job)).toBe(false);
  expect(validJob(job,'qwen')).toBe(false);
  expect(validJob({...job,anchor:'//example.org/chat/123456789'},'kimi')).toBe(false);
  expect(validJob({...job,extended:true},'kimi')).toBe(false);
  expect(validJob({...job,entries:[{path:'/c/wrong-chat',pending:true}]},'kimi')).toBe(false);
  expect(validListing({path:anchor,revision:123},'kimi')).toBe(false);
  expect(backfillPath('qwen','/chat/user-long?share=1')).toBeNull();
});

it('requires the anchor to remain in the same list with the same account presentation',async()=>{
  const bound=await bindSidebar(document,'kimi');
  const img=document.querySelector('img')!;
  img.src='https://example.org/default.png?s=2';
  expect(()=>bound.check()).not.toThrow();
  img.src='https://example.org/changed.png';
  expect(()=>bound.check()).toThrow('account');
  img.src='https://example.org/default.png';
  document.querySelector('aside')!.innerHTML=item(next);
  expect(()=>bound.check()).toThrow('account');
  await expect(bindSidebar(document,'kimi',anchor,bound.scope)).rejects.toThrow('account');
  document.querySelector('aside')!.innerHTML=item(anchor);
  document.body.insertAdjacentHTML('afterbegin',aside(next));
  expect(()=>bound.check()).toThrow('account');
});

it('never enrolls messages, hidden navigation, foreign links or mismatched Kimi identifiers',async()=>{
  document.body.insertAdjacentHTML('afterbegin','<main>'+aside(next)+'</main><div hidden>'+aside(next)+'</div>');
  const last=document.querySelectorAll('aside')[2];
  last.insertAdjacentHTML('beforeend',item('https://example.org'+next)+item(next).replace('class=', 'data-chat-drag-id="different" class='));
  const scan=await discoverSidebar(document,'kimi',async()=>true,async()=>{},async ms=>{vi.advanceTimersByTime(ms);});
  expect(scan).toEqual({items:[{path:anchor}],exhausted:false,reason:'partial'});
});

it('waits for late pages, ignores a decorative hidden avatar and checks the actual navigation inside the app shell',async()=>{
  document.body.innerHTML='<main class="chat-app"><bard-sidenav><img class="mavatar-image" aria-hidden="true" src="https://example.org/photo">'+
    '<conversations-list><a href="/app/session123">First</a></conversations-list></bard-sidenav></main>';
  const binding=await bindSidebar(document,'gemini-web');
  const list=document.querySelector('conversations-list')!;
  let elapsed=0;
  const scan=await discoverSidebar(document,'gemini-web',async()=>{binding.check();return true;},async()=>{},async ms=>{
    vi.advanceTimersByTime(ms);elapsed+=ms;
    if(elapsed>=7800&&list.childElementCount===1) list.insertAdjacentHTML('beforeend','<a href="/app/session456">Next</a>');
  });
  expect(scan.items).toEqual([{path:'/app/session123'},{path:'/app/session456'}]);
});

it('rejects a foreign agent id or conflicting sidebar and row ids',()=>{
  const el=document.createElement('div');
  el.setAttribute('dt-cid','fixture-conversation');
  el.setAttribute('dt-agent-id','fixture-agent');
  el.dataset.conversationId='fixture-conversation';
  expect(sidebarPath('yuanbao',el)).toBe('/chat/fixture-agent/fixture-conversation');
  el.setAttribute('dt-agent-id','../invalid');
  expect(sidebarPath('yuanbao',el)).toBeNull();
  el.setAttribute('dt-agent-id','fixture-agent');
  el.setAttribute('dt-cid','something-else');
  expect(sidebarPath('yuanbao',el)).toBeNull();
});

it('keeps position gaps and occurrence numbers between batches',()=>{
  const b=historyBatches({provider:'yuanbao',session:'fixture',incomplete:true,title:'Example',
    turns:Array.from({length:26},(_,i)=>({role:'user' as const,text:'Repeated',rendered_index:i+2}))},1,'yuanbao');
  expect(b[1]).toMatchObject({host:'yuanbao.tencent.com',provider:'yuanbao',history:true});
  expect(b[1].turns[0]).toMatchObject({occurrence:24,index:26,rendered_index:26});
});

it('interrupts discovery without acknowledging the list',async()=>{
  const progress=vi.fn();
  await expect(discoverSidebar(document,'kimi',async()=>false,progress)).rejects.toThrow('cancelled');
  expect(progress).not.toHaveBeenCalled();
});

it('strips only the sidebar attribution parameter on Kimi',()=>{
  const el=document.createElement('a');
  el.setAttribute('href',anchor+'?chat_enter_method=sidebar');
  expect(sidebarPath('kimi',el)).toBe(anchor);
  for (const query of ['?private=0','?chat_enter_method=sidebar&share=true','?chat_enter_method=sidebar#redirect']) {
    el.setAttribute('href',anchor+query);
    expect(sidebarPath('kimi',el)).toBeNull();
  }
});
