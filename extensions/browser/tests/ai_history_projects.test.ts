// @vitest-environment-options {"url":"https://chatgpt.com/"}
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { META_EVENT } from '../src/ai_metadata_dom';
import { discoverProjects } from '../src/ai_history_projects';

const active = async () => true;
const noop = async () => {};
const chat = (name: string, id = 'g-demo') => '<div data-sidebar-archive-chatgpt-id="' + name +
  '"><a href="/g/' + id + '/c/' + name + '">Example</a></div>';
let sidebar: HTMLElement;

function addProject(id = 'g-demo', expanded = false) {
  const group = document.createElement('div');
  group.setAttribute('data-chatgpt-project-conversation-drop-target','');
  group.innerHTML = '<div data-app-action-sidebar-project-row data-sidebar-project-mode="chatgpt" ' +
    'data-sidebar-project-expandable="true" data-app-action-sidebar-project-id="' + id + '">' +
    '<button type="button" data-sidebar-row-label data-interactive-row-button data-state="closed" ' +
    'aria-expanded="' + expanded + '">Example</button><button type="button">Menu</button></div>' +
    '<div data-sidebar-archive-list></div>';
  const list = group.querySelector<HTMLElement>('[data-sidebar-archive-list]')!;
  const button = group.querySelector('button')!;
  list.hidden = !expanded;
  const toggle = vi.fn(()=>{
    list.hidden = !list.hidden;
    button.setAttribute('aria-expanded',String(!list.hidden));
  });
  button.addEventListener('click',toggle);
  sidebar.append(group);
  return {group,button,list,toggle};
}

function addMore(list: HTMLElement, label = '展开显示') {
  const more = document.createElement('button');
  more.type = 'button';
  more.setAttribute('aria-disabled','false');
  more.setAttribute('aria-busy','false');
  more.textContent = label;
  list.append(more);
  return more;
}

beforeEach(()=>{
  document.body.innerHTML = '<aside><nav data-app-action-sidebar-scroll></nav></aside>';
  sidebar = document.querySelector('[data-app-action-sidebar-scroll]')!;
});
afterEach(()=>{
  document.body.replaceChildren();
  history.replaceState(null,'','/');
  vi.useRealTimers();
});

it('expands and exhausts each project independently, including a fully overlapping first page',async()=>{
  const first = addProject();
  first.list.innerHTML = chat('one') + chat('two');
  const second = addProject('g-second',true);
  second.list.innerHTML = chat('one','g-second');
  const more = addMore(second.list);
  const page = vi.fn(()=>{
    more.insertAdjacentHTML('beforebegin',chat('three','g-second'));
    more.remove();
    const last = addMore(second.list,'Show more');
    last.onclick = ()=>{
      last.insertAdjacentHTML('beforebegin',chat('four','g-second'));
      last.remove();
    };
  });
  more.addEventListener('click',page);
  const progress = vi.fn(noop);
  const r = await discoverProjects(document,active,progress,noop);
  expect(r.state).toBe('visible');
  expect(r.items.map(i=>i.path)).toEqual(['/g/g-demo/c/one','/g/g-demo/c/two',
    '/g/g-second/c/three','/g/g-second/c/four']);
  expect(r.items.every(i=>Object.keys(i).sort().join() === 'path,sources')).toBe(true);
  expect(first.toggle).toHaveBeenCalledTimes(2);
  expect(second.toggle).not.toHaveBeenCalled();
  expect(page).toHaveBeenCalledOnce();
  expect(progress).toHaveBeenCalledTimes(3);
  expect(first.list.hidden).toBe(true);
  expect(second.list.hidden).toBe(false);
});

it('associates revision metadata with the native ID before collapsing a project',async()=>{
  const {list} = addProject();
  list.innerHTML = chat('one');
  const respond = (evt: Event) => {
    const name = (evt as CustomEvent<string>).detail;
    window.dispatchEvent(new CustomEvent(META_EVENT + ':' + name,{detail:'[[0,1704067200123]]'}));
  };
  window.addEventListener(META_EVENT,respond);
  try {
    const result = await discoverProjects(document,active,noop,noop);
    expect(result.items).toEqual([{path:'/g/g-demo/c/one',sources:['project'],revision:1704067200123}]);
  } finally { window.removeEventListener(META_EVENT,respond); }
});

it('allows late list hydration but reports a stalled more control without repeated clicks',async()=>{
  const {list} = addProject();
  const stalled = vi.fn();
  let ticks = 0;
  const result = await discoverProjects(document,active,noop,async()=>{
    if (++ticks === 3) {
      list.innerHTML = chat('one');
      addMore(list).onclick = stalled;
    }
  });
  expect(result).toEqual({state:'partial',items:[{path:'/g/g-demo/c/one',sources:['project']}]});
  expect(stalled).toHaveBeenCalledOnce();
  expect(list.hidden).toBe(true);
});

it('rejects foreign, mismatched and unbound links and never clicks content, links or chat menus',async()=>{
  const {list} = addProject('g-demo',true);
  list.innerHTML = chat('one') + chat('two','g-another') + chat('three').replace('c/three','c/four') +
    chat('five').replace('href="/','href="https://example.org/') + '<a href="/g/g-demo/c/unbound">X</a>';
  const risky = vi.fn();
  addMore(list.querySelector('div')!).onclick = risky;
  addMore(list.querySelector('a')!).onclick = risky;
  addMore(document.body).onclick = risky;
  const bad = addMore(list);
  bad.removeAttribute('aria-busy');
  bad.onclick = risky;
  const r = await discoverProjects(document,active,noop,noop);
  expect(r).toEqual({state:'partial',items:[{path:'/g/g-demo/c/one',sources:['project']}]});
  expect(risky).not.toHaveBeenCalled();
});

it('requires an unambiguous project, button and sidebar',async()=>{
  await expect(discoverProjects(document,active,noop,noop)).resolves.toMatchObject({state:'unavailable'});
  const first = addProject('g-evil/../../');
  const dup = addProject();
  addProject();
  const hidden = addProject('g-hidden');
  hidden.group.hidden = true;
  const noButton = addProject('g-malformed');
  noButton.button.removeAttribute('data-interactive-row-button');
  await expect(discoverProjects(document,active,noop,noop)).resolves.toEqual({state:'partial',items:[]});
  for (const row of [first,dup,hidden,noButton]) expect(row.toggle).not.toHaveBeenCalled();
  document.body.append(sidebar.cloneNode(true));
  await expect(discoverProjects(document,active,noop,noop)).resolves.toEqual({state:'unavailable',items:[]});
});

it('never restores the row or publishes new IDs after an account change',async()=>{
  const row = addProject();
  row.list.innerHTML = chat('one');
  const progress = vi.fn(noop);
  let valid = true;
  await expect(discoverProjects(document,async()=>{
    if (!valid) throw Error('account');
    return true;
  },progress,async()=>{valid=false;})).rejects.toThrow('account');
  expect(progress).not.toHaveBeenCalled();
  expect(row.toggle).toHaveBeenCalledOnce();
});

it('does not click a stale button after permission is withdrawn on progress',async()=>{
  const row = addProject();
  row.list.innerHTML = chat('one');
  const risky = vi.fn();
  addMore(row.list).onclick = risky;
  let owned = true;
  await expect(discoverProjects(document,async()=>owned,async()=>{owned=false;},noop)).rejects.toThrow('cancelled');
  expect(risky).not.toHaveBeenCalled();
  expect(row.toggle).toHaveBeenCalledOnce();
});

it('enforces the deadline and only restores the row opened in the managed tab', async()=>{
  vi.useFakeTimers();
  const first = addProject();
  const second = addProject('g-second');
  const result = await discoverProjects(document,active,noop,async()=>{vi.setSystemTime(Date.now()+91_000);});
  expect(result.state).toBe('partial');
  expect(first.toggle).toHaveBeenCalledTimes(2);
  expect(second.toggle).not.toHaveBeenCalled();
});

it('refuses a temporary, share or conversation page before toggling anything',async()=>{
  const {toggle} = addProject();
  history.replaceState(null,'','/c/one');
  await expect(discoverProjects(document,active,noop,noop)).rejects.toThrow('changed');
  history.replaceState(null,'','/');
  document.body.insertAdjacentHTML('afterbegin','<section data-share-view="true"></section>');
  await expect(discoverProjects(document,active,noop,noop)).rejects.toThrow('changed');
  expect(toggle).not.toHaveBeenCalled();
});
