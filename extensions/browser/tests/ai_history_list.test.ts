import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { discoverHistory, historyAccount, historyLink } from '../src/ai_history_list';

const link = (id:string) => '<a href="/c/'+id+'">Example</a>';
let list:HTMLElement;
const active = async () => true;
const advance = async () => {};

beforeEach(()=>{
  document.body.innerHTML = '<aside><nav><div data-app-action-sidebar-scroll style="overflow-y:auto"></div></nav></aside>';
  list = document.querySelector('[data-app-action-sidebar-scroll]')!;
});
afterEach(()=>{
  document.documentElement.removeAttribute('data-theme-account-id');
  document.documentElement.removeAttribute('data-theme-user-id');
  vi.unstubAllGlobals();
});

it('binds the account and workspace without retaining raw identifiers',async()=>{
  if (!crypto.subtle) vi.stubGlobal('crypto',(await vi.importActual<{webcrypto:Crypto}>('node:crypto')).webcrypto);
  await expect(historyAccount(document)).rejects.toThrow('login');
  const html = document.documentElement;
  html.dataset.themeUserId='example-user';
  html.dataset.themeAccountId='example-account';
  const scope=await historyAccount(document);
  expect(scope).toMatch(/^[a-f0-9]{64}$/);
  html.dataset.themeAccountId='example-other';
  expect(await historyAccount(document)).not.toBe(scope);
});

it('only follows canonical chat links from the sidebar; ignores content, credentials, temporary and mismatched links', async()=>{
  document.body.insertAdjacentHTML('beforeend','<main><nav>'+link('not-in-sidebar')+'</nav></main>');
  list.innerHTML = link('first')+link('first')+
    '<a href="/g/g-demo/c/demo-session/">Example</a>'+
    '<a href="https://chatgpt.com.example.org/c/other">X</a><a href="/share/share-key">X</a>'+
    '<a href="/c/other?temporary-chat=1">X</a><a href="/c/other#temp">X</a>'+
    '<div hidden>'+link('hidden')+'</div><form>'+link('draft')+'</form>'+
    '<div data-sidebar-archive-chatgpt-id="different">'+link('wrong')+'</div>';
  const r=await discoverHistory(document,active,advance,advance);
  expect(r).toEqual({items:[{path:'/c/first'},{path:'/g/g-demo/c/demo-session'}],exhausted:true,reason:''});
  const a=list.querySelector('a')!;
  a.dataset.updatedAt='last week';
  expect(historyLink(a)).toEqual({path:'/c/first'});
  a.dataset.updatedAt='2024-01-01T00:00:00Z';
  expect(historyLink(a)?.revision).toBe(Date.UTC(2024,0,1));
});

it('never promotes a conflicting repeated link to a stable revision',async()=>{
  list.innerHTML=['2025-01-01','2025-02-01','2025-01-01'].map(day=>
    '<a href="/c/item" data-updated-at="'+day+'T00:00:00Z">Sample</a>').join('');
  const r=await discoverHistory(document,active,advance,advance);
  expect(r.items).toEqual([{path:'/c/item',revisionConflict:true}]);
});

it('merges recycled anchors while paging, waits for late additions and reports progress',async()=>{
  list.innerHTML=link('a');
  let height=300;
  Object.defineProperties(list,{clientHeight:{value:100},scrollHeight:{get:()=>height}});
  let last=0;
  const progress=vi.fn(advance);
  const data=await discoverHistory(document,active,progress,async()=>{
    const a=list.querySelector('a')!;
    if(list.scrollTop>=200){
      if(++last>1) {height=380;a.href='/c/c';}
    } else if(list.scrollTop>=70)a.href='/c/b';
  });
  expect(data.items.map(it=>it.path)).toEqual(['/c/a','/c/b','/c/c']);
  expect(progress).toHaveBeenCalled();
  expect(data.exhausted).toBe(true);
});

it('reports stalled pagination and collapsed history without claiming completion',async()=>{
  list.innerHTML=link('first')+'<button>Load more chats</button>';
  const load=vi.fn();
  list.querySelector('button')!.onclick=load;
  expect(await discoverHistory(document,active,advance,advance)).toMatchObject({exhausted:false,reason:'partial'});
  expect(load).toHaveBeenCalledTimes(1);
  list.innerHTML=link('first')+'<section data-app-action-sidebar-section-collapsed="true"></section>';
  expect(await discoverHistory(document,active,advance,advance)).toMatchObject({exhausted:false});
});

it('never turns a missing or logged-out list into an empty success',async()=>{
  await expect(discoverHistory(document,active,advance,advance)).rejects.toThrow('empty');
  list.remove();
  await expect(discoverHistory(document,active,advance,advance)).rejects.toThrow('list');
  await expect(discoverHistory(document,async()=>false,advance,advance)).rejects.toThrow('cancelled');
});
