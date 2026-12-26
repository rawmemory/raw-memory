import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { nearbyTurns, readBackfillThread } from '../src/ai_backfill_reader';

const kimi = 'https://www.kimi.com/chat/fixture1';
const yuanbao = 'https://yuanbao.tencent.com/chat/agent/fixture1';
const qwen = 'https://www.qianwen.com/chat/fixture1';
const gemini = 'https://gemini.google.com/app/fixture1';
const deepseek = 'https://chat.deepseek.com/a/chat/s/fixture1';
const claude = 'https://claude.ai/chat/fixture1';
const doubao = 'https://www.doubao.com/chat/fixture1';
const route = (value: string) => Object.defineProperty(document, 'URL', {value, configurable:true});

beforeEach(() => {
  vi.useFakeTimers();
  document.body.replaceChildren();
});
afterEach(() => {
  vi.useRealTimers();
  Reflect.deleteProperty(document, 'URL');
  document.body.replaceChildren();
});

async function read(url: string, active = async () => true, blocked: string[] = []) {
  route(url);
  const result = readBackfillThread(document, url, active, false, blocked);
  void result.catch(() => null);
  await vi.runAllTimersAsync();
  return result;
}

function view(windows: string[], cls = 'chat-detail-main', reverse = false) {
  document.body.innerHTML = '<aside>' + pair(80) + '</aside><main><section class="' + cls +
    '" style="flex-direction:' + (reverse ? 'column-reverse' : 'column') +
    '"><div>' + windows[0] + '</div></section><form>' + pair(81) + '</form></main>';
  const el = document.querySelector('section')!;
  const range = 75 * (windows.length - 1);
  const moves: number[] = [];
  let offset = 0;
  Object.defineProperties(el, {
    clientHeight:{value:100}, scrollHeight:{value:range + 100,configurable:true},
    scrollTop:{
      configurable:true,
      get:() => offset,
      set:(n: number) => {
        moves.push(n);
        offset = n;
        el.firstElementChild!.innerHTML = windows[(n + (reverse ? range : 0)) / 75];
      },
    },
  });
  return moves;
}

const pair = (n: number) => '<div class="chat-content-item chat-content-item-user" data-archer-id="'
  + ('u'+n).padEnd(20,'x') + '">Ask</div><div class="chat-content-item chat-content-item-assistant" data-archer-id="'
  + ('a'+n).padEnd(20,'x') + '">Reply</div>';
const yuan = (n: number) => {
  const speaker = n % 2 ? 'human' : 'ai';
  return '<div class="agent-chat__list__item agent-chat__list__item--' + speaker +
    '" data-conv-id="fixture1_' + n + '" data-conv-idx="' + n + '" data-conv-speaker="' + speaker + '">Repeat</div>';
};
function round(n: number) {
  const id = 'a'.repeat(32) + '-fixture' + n;
  return '<div data-chat-list-key="' + id + '" data-chat-list-index="' + n + '"><div class="chat-round" data-chat="' + id +
    '"><div data-chat-question-wrap="' + id + '">Ask</div><div data-chat-answers-wrap="' + id +
    '"><div class="answer-common-card"><div class="qk-markdown">Reply</div></div></div></div></div>';
}

describe('dedicated backfill tab', () => {
  it.each([false, true])('joins Kimi windows by row ID with repeated text, reversed=%s', async reverse => {
    const moves = view([pair(1)+pair(2), pair(2)+pair(3), pair(3)+pair(4)], 'chat-detail-main', reverse);
    const page = await read(kimi);
    expect(moves).toEqual(reverse ? [0,-75,-150] : [150,75,0]);
    expect(page.turns.map(t => t.rendered_key?.slice(0,2))).toEqual(['u1','a1','u2','a2','u3','a3','u4','a4']);
    expect(page.turns.every(t => !t.id && !t.at)).toBe(true);
    expect(page.incomplete).toBe(false);
  });

  it('fills a previously missing Yuanbao prefix when all rows become visible', async () => {
    const groups = Array.from({length:24}, (_,i) => yuan(i+1));
    const moves = view([groups.join(''), groups.slice(10).join('')], 'agent-chat__list__content');
    const page = await read(yuanbao);
    expect(moves).toEqual([75,0]);
    expect(page.turns.map(t => t.rendered_index)).toEqual(groups.map((_,i) => i));
    expect(page.incomplete).toBe(false);
  });

  it('keeps absolute slots and unresolved gaps across virtual Yuanbao windows', async () => {
    view([yuan(1)+yuan(2), yuan(5)+yuan(6)],'agent-chat__list');
    const page = await read(yuanbao);
    expect(page.turns.map(t => t.rendered_index)).toEqual([0,1,4,5]);
    expect(page.incomplete).toBe(true);
  });

  it('keeps both Qianwen roles per rendered group and validates the session', async () => {
    const render = (s: string) => '<div data-session-switch-state="ready" data-session-id="fixture1">' + s + '</div>';
    view([render(round(0)+round(1)),render(round(1))], 'message-list-scroll-container');
    const page = await read(qwen);
    expect(page.turns.map(t => [t.role, t.rendered_key?.at(-1)])).toEqual([
      ['user','0'], ['assistant','0'], ['user','1'], ['assistant','1'],
    ]);
    expect(page.incomplete).toBe(false);
    view([render(round(0)).replace('id="fixture1"', 'id="other"')]);
    await expect(read(qwen)).rejects.toThrow('unreadable');
  });

  it('aligns Gemini rounds with distinct roles as an older virtual window arrives', async () => {
    const row = (n: number) => '<div id="' + String(n).padStart(16,'0') +
      '"><user-query>Ask</user-query><model-response>Reply</model-response></div>';
    const wrap = (s: string) => '<infinite-scroller>' + s + '</infinite-scroller>';
    view([wrap(row(1)+row(2)), wrap(row(2)+row(3))]);
    const page = await read(gemini);
    expect(page.turns.map(t => t.pair?.at(-1))).toEqual(['1','1','2','2','3','3']);
    expect(page.incomplete).toBe(false);
  });

  it('does not stitch unidentifiable messages by repeated text', async () => {
    const pair = '<div class="ds-user-message">Ask</div><div class="ds-assistant-message">Reply</div>';
    view([pair+pair,pair+pair]);
    const page = await read(deepseek);
    expect(page.turns).toHaveLength(4);
    expect(page.incomplete).toBe(true);
  });

  it('waits for lazy loading, excludes streaming text and retains per-message times only', async () => {
    setTimeout(() => {
      document.body.innerHTML = '<main><div data-testid="send_message"><div data-testid="message_content" ' +
        'data-message-id="u">Ask</div></div><div data-testid="receive_message" data-streaming="true">Early</div></main>';
    }, 650);
    setTimeout(() => {
      document.querySelector('[data-testid="receive_message"]')!.outerHTML =
        '<div data-testid="receive_message" data-created-at="1700000001">Answer</div>';
    }, 2300);
    const page = await read(doubao);
    expect(page.turns.map(t => [t.id,t.text,t.at])).toEqual([['u','Ask',undefined],[undefined,'Answer',1700000001000]]);
  });

  it('marks a persistent load cue and an unfinished Claude response without interacting', async () => {
    document.body.innerHTML = '<main><button data-testid="load-more-messages">Load</button>' +
      '<div data-testid="user-message">Ask</div><div data-testid="assistant-message" data-streaming="true">Draft</div></main>';
    const click = vi.fn();
    document.querySelector('button')!.addEventListener('click', click);
    const page = await read(claude);
    expect(page.turns).toEqual([{role:'user', text:'Ask'}]);
    expect(page.incomplete).toBe(true);
    expect(click).not.toHaveBeenCalled();
  });

  it('rediscovers the real scroll host after hydration creates overflow', async () => {
    view([pair(1)+pair(2),pair(2)]);
    const host = document.querySelector('section')!;
    let ready = false;
    Object.defineProperty(host, 'scrollHeight', {get:() => ready ? 175 : 100});
    setTimeout(() => { ready = true; }, 700);
    const page = await read(kimi);
    expect(page.turns.map(t => t.rendered_key?.slice(0,2))).toEqual(['u1','a1','u2','a2']);
    expect(page.incomplete).toBe(false);
  });

  it('bounds a viewport that refuses to move to the latest messages', async () => {
    view([pair(1), pair(2)]);
    const host = document.querySelector('section')!;
    Object.defineProperty(host, 'scrollTop', {get:() => 0, set:() => {}});
    const start = Date.now();
    const page = await read(kimi);
    expect(page.incomplete).toBe(true);
    expect(Date.now() - start).toBeLessThan(6000);
  });

  it('retains a lost tail warning after the surviving window is fully expanded', async () => {
    view([pair(1)+pair(2),pair(2),pair(3)]);
    const page = await read(kimi);
    expect(page.turns.map(t => t.rendered_key?.slice(0,2))).toEqual(['u1','a1','u2','a2']);
    expect(page.incomplete).toBe(true);
  });

  it.each([true,false])('returns stable partial history at 145s only after final approval=%s', async allowed => {
    view([pair(1)+pair(2),pair(2)]);
    const start = Date.now();
    let delayed = false, final = false;
    const result = read(kimi, async () => {
      if (delayed) { final = true; return allowed; }
      if (Date.now() - start >= 3000) {
        vi.setSystemTime(start + 145_001);
        delayed = true;
      }
      return true;
    });
    if (allowed) {
      const page = await result;
      expect(page.incomplete).toBe(true);
      expect(page.turns.map(t => t.rendered_key?.slice(0,2))).toEqual(['u2','a2']);
    } else await expect(result).rejects.toThrow('cancelled');
    expect(final).toBe(true);
  });

  it('waits for Doubao to prepend, restore its scroll offset and settle after a transient top row', async () => {
    const id = (i: number) => String(i).padStart(17,'1');
    const rows = (n: number, count = 4) => Array.from({length:count}, (_, j) => {
      const i = n + j;
      return '<div class="v_list_row"><div data-testid="' + (i%2 ? 'send_message' : 'receive_message') +
        '"><div data-testid="message_content" data-message-id="' + id(i) + '">Body</div></div></div>';
    }).join('');
    document.body.innerHTML = '<main><div class="scroller v_list_scroller-test" style="overflow-y:auto">' +
      '<div class="scroller_content"><div class="list_items">' + rows(7) + '</div></div></div></main>';
    const host = document.querySelector('.scroller')!, list = document.querySelector('.list_items')!;
    const moves: number[] = [];
    let height = 175, offset = 0, replacedAt = 0;
    Object.defineProperties(host, {
      clientHeight:{value:100}, scrollHeight:{get:() => height},
      scrollTop:{
        get:() => offset,
        set:(n: number) => {
          offset = n;
          moves.push(n);
          if (n) {
            list.innerHTML = rows(n === height - 100 ? 7 : 5);
            return;
          }
          if (height === 175) {
            list.innerHTML = rows(5);
            setTimeout(() => { height += 75; offset += 75; }, 5200);
          } else {
            list.innerHTML = rows(99,1);
            setTimeout(() => { list.innerHTML = rows(3); replacedAt = Date.now(); }, 1500);
          }
        },
      },
    });
    const page = await read(doubao);
    expect(moves).toEqual([75,0,0,150,75,0]);
    expect(replacedAt).toBeGreaterThan(0);
    expect(Date.now() - replacedAt).toBeGreaterThanOrEqual(7000);
    expect(page.turns.map(t => t.id)).toEqual(Array.from({length:8}, (_,i) => id(3+i)));
    expect(page.incomplete).toBe(false);
  });

  it('does not reinterpret a changed Kimi row role as a distinct key', async () => {
    view([pair(1)+pair(2).replace('item-assistant','item-user'),pair(2)]);
    await expect(read(kimi)).rejects.toThrow('unreadable');
  });

  it('keeps one partial view when row IDs change during hydration', async () => {
    const hydrated = pair(1).replace('item-user"', 'item-user" data-message-id="user1"')
      .replace('item-assistant"', 'item-assistant" data-message-id="answer1"');
    view([hydrated, pair(1)]);
    const page = await read(kimi);
    expect(page.incomplete).toBe(true);
    expect(page.turns.map(t => t.id)).toEqual(['user1','answer1']);
  });

  it('keeps source times within one second and quarantines larger conflicts across later windows', async () => {
    const timed = (seconds: number) => pair(2).replace('item-user"', 'item-user" data-created-at="' + seconds + '"');
    view([pair(1)+pair(2),timed(1700000001)]);
    const page = await read(kimi);
    expect(page.turns.map(t => t.at)).toEqual([undefined,undefined,1700000001000,undefined]);
    view([pair(1)+timed(1700000000),timed(1700000001)]);
    expect((await read(kimi)).turns[2].at).toBe(1700000000000);
    view([pair(1)+timed(1700000001),timed(1700000003),timed(1700000001)]);
    const conflict = (await read(kimi)).turns[2];
    expect(conflict.time_conflict).toBe(true);
    expect(conflict.at).toBeUndefined();
    expect(conflict.time_source).toBeUndefined();
  });

  it('refuses conflicting messages for the same anchor', async () => {
    view([pair(1)+pair(2).replace('Reply','Other'),pair(2)]);
    await expect(read(kimi)).rejects.toThrow('unreadable');
  });

  it('refuses a route change, privacy change or cancellation during a read', async () => {
    document.body.innerHTML = '<main>' + pair(1) + '</main>';
    setTimeout(() => route('https://www.kimi.com/chat/other'), 700);
    await expect(read(kimi)).rejects.toThrow('changed');
    setTimeout(() => document.querySelector('main')!.setAttribute('data-temporary-chat','true'), 700);
    await expect(read(kimi)).rejects.toThrow('changed');
    document.querySelector('main')!.removeAttribute('data-temporary-chat');
    let checks = 0;
    await expect(read(kimi, async () => ++checks < 2)).rejects.toThrow('cancelled');
    await expect(read(kimi, () => new Promise<boolean>(() => {}))).rejects.toThrow('cancelled');
  });

  it('respects blocked domains, private routes, wrong providers and empty histories', async () => {
    await expect(read(kimi, async () => true,['kimi.com'])).rejects.toThrow('disabled');
    await expect(read(kimi + '?temporary=true')).rejects.toThrow('changed');
    await expect(read('https://chatgpt.com/c/fixture1')).rejects.toThrow('changed');
    await expect(read(kimi)).rejects.toThrow('unreadable');
  });
});

it('ignores detached media rows retained far outside a virtualized message band',()=>{
  const pane=document.createElement('div');
  document.body.append(pane);
  const box=(top:number,height:number)=>({top,bottom:top+height,height} as DOMRect);
  pane.getBoundingClientRect=()=>box(200,1000);
  const turns=[['lower',1000],['earlier',30],['distant',3800]].map(([k,y])=>{
    const row=document.createElement('div');
    row.className='v_list_row';
    row.innerHTML='<div data-testid="message_content" data-message-id="'+k+'"></div>';
    row.getBoundingClientRect=()=>box(Number(y),300);
    pane.append(row);
    return {id:String(k),role:'assistant' as const,text:'Repeated'};
  });
  const page={title:'Fixture',session:'example',provider:'doubao',turns,incomplete:false};
  expect(nearbyTurns(pane,page)?.turns.map(t=>t.id)).toEqual(['earlier','lower']);
  pane.getBoundingClientRect=()=>box(8000,1000);
  expect(nearbyTurns(pane,page)).toBeNull();
});

it('retains unambiguous replies while excluding a disputed Doubao body from every window',async()=>{
  const row=(i:number,body:string)=>'<div data-testid="'+(i%2?'receive_message':'send_message')+
    '"><div data-testid="message_content" data-message-id="m'+i+'">'+body+'</div></div>';
  view([row(0,'Start')+row(1,'First')+row(2,'Variant')+row(3,'Reply'),row(2,'Earlier')+row(3,'Reply')+row(4,'Next')+row(5,'End')]);
  const result=await read(doubao);
  expect(result.incomplete).toBe(true);
  expect(result.turns.map(t=>t.text)).toEqual(['Start','First','Reply','Next','End']);
});

const message = (n: number, body = 'Repeat') =>
  '<div class="v_list_row"><div data-testid="' + (n%2 ? 'receive_message' : 'send_message') +
  '"><div data-testid="message_content" data-message-id="m' + n + '">' + body + '</div></div></div>';
const band = (n: number, size = 4) => Array.from({length:size}, (_,i) => message(n+i)).join('');
const ids = (count: number) => Array.from({length:count}, (_,i) => 'm' + i);

function scrollingBands(range: number, render: (n: number) => string, adjust = (n: number) => n) {
  document.body.innerHTML = '<main><div class="scroller v_list_scroller-test" style="overflow-y:auto">' +
    render(0) + '</div></main>';
  const host = document.querySelector('.scroller')!;
  const moves: number[] = [];
  let offset = 0;
  Object.defineProperties(host, {
    clientHeight: {value:100},
    scrollHeight: {value:range+100},
    scrollTop: {
      get: () => offset,
      set: (n: number) => {
        moves.push(n);
        offset = adjust(n);
        host.innerHTML = render(offset);
      },
    },
  });
  return moves;
}

describe('virtualized conversation continuity', () => {
  it('renews a progressing read beyond 255s, including the final lease', async () => {
    const start = Date.now();
    const moves = scrollingBands(750, n => band(n/75*2), n => {
      if (n !== 750) vi.setSystemTime(Date.now() + 26_000);
      return n;
    });
    const active = vi.fn(async () => true);
    const result = await read(doubao, active);
    expect(Date.now() - start).toBeGreaterThan(255_000);
    expect(active.mock.calls.length).toBeGreaterThan(moves.length);
    expect(result.turns.map(t => t.id)).toEqual(ids(24));
    expect(result.incomplete).toBe(false);
  });

  it('recovers repeated first-scroll resets and a later jump to the same-size tail', async () => {
    let resets = 4, jump = true;
    const moves = scrollingBands(225, n => band(n/75*2), n => {
      if (n === 150 && resets-- > 0) return 225;
      if (n === 75 && jump) { jump = false; return 225; }
      return n;
    });
    const result = await read(doubao);
    expect(moves.slice(-4)).toEqual([75,150,75,0]);
    expect(result.turns.map(t => t.id)).toEqual(ids(10));
    expect(result.incomplete).toBe(false);
  });

  it('retraces an unanchored jump and carries both bands through a newly observed bridge', async () => {
    const moves = scrollingBands(150, n => n === 150 ? band(6) : n > 75 ? band(4) : n ? band(2) : band(0));
    const result = await read(doubao);
    expect(moves).toEqual([150,0,150,75,112.5,75,0]);
    expect(result.turns.map(t => t.id)).toEqual(ids(10));
    expect(result.incomplete).toBe(false);
  });

  it('leaves a persistent missing overlap incomplete without concatenating unverified segments', async () => {
    const moves = scrollingBands(150, n => n === 150 ? band(6) : band(0));
    const result = await read(doubao);
    expect(moves.length).toBeLessThanOrEqual(8);
    expect(result.turns.map(t => t.id)).toEqual(['m6','m7','m8','m9']);
    expect(result.incomplete).toBe(true);
  });

  it('does not mistake a 20-message pause longer than 15 seconds for the start', async () => {
    document.body.innerHTML = '<main>' + band(2,20) + '</main>';
    let calls = 0;
    const result = await read(doubao, async () => {
      if (++calls === 2) vi.setSystemTime(Date.now() + 17_000);
      if (calls === 3) document.querySelector('main')!.insertAdjacentHTML('afterbegin', band(0,2));
      if (calls === 4) vi.setSystemTime(Date.now() + 16_000);
      return true;
    });
    expect(result.turns.map(t => t.id)).toEqual(ids(22));
    expect(result.incomplete).toBe(false);
  });

  it('retains a settled top overlap that the next prepend removes before completion', async () => {
    scrollingBands(75, n => n ? band(4) : band(2), n => {
      if (!n) setTimeout(() => { document.querySelector('.scroller')!.innerHTML = band(0); }, 4800);
      return n;
    });
    const result = await read(doubao);
    expect(result.turns.map(t => t.id)).toEqual(ids(8));
    expect(result.incomplete).toBe(false);
  });

  it('keeps a settled extension of a temporary prefix but quarantines a longer rewrite', async () => {
    view([band(0,2)+message(2,'Prompt continued')+message(3,'Rewritten answer')+band(4,2),
      message(2,'Prompt')+message(3,'First')+band(4)]);
    const result = await read(doubao);
    expect(result.turns.map(t => t.id)).toEqual(['m0','m1','m2','m4','m5','m6','m7']);
    expect(result.turns[2].text).toBe('Prompt continued');
    expect(result.incomplete).toBe(true);
  });

  it('expands a growing list through tail resets before collecting any body', async () => {
    document.body.innerHTML = '<main><section class="scroller" style="overflow-y:auto">' + band(6) + '</section></main>';
    const host = document.querySelector('section')!;
    let range = 75, offset = 0, scanning = false;
    const moves: number[] = [];
    Object.defineProperties(host, {
      clientHeight:{value:100}, scrollHeight:{get:() => range+100},
      scrollTop:{
        get:() => offset,
        set:(n: number) => {
          moves.push(n);
          offset = n;
          if (n === 225) scanning = true;
          const index = scanning ? n/75*2 : n ? 6 : 6 - range/75*2;
          host.innerHTML = band(index);
          if (scanning) return;
          for (const el of host.querySelectorAll('[data-testid="message_content"]')) {
            Object.defineProperty(el, 'textContent', {get: () => { throw Error('preload body read'); }});
          }
          if (!n && range < 225) setTimeout(() => {
            range += 75;
            offset = range;
            host.innerHTML = band(6);
          }, 4200);
        },
      },
    });
    const result = await read(doubao);
    expect(moves).toEqual([75,0,0,0,225,150,75,0]);
    expect(result.turns.map(t => t.id)).toEqual(ids(10));
    expect(result.incomplete).toBe(false);
  });

  it('waits for the original tail ID after returning from preload', async () => {
    let tails = 0;
    const moves = scrollingBands(150, n => {
      if (n === 150 && ++tails === 2) {
        setTimeout(() => { document.querySelector('.scroller')!.innerHTML = band(4); }, 2800);
        return band(4,2);
      }
      return band(n/75*2);
    });
    const result = await read(doubao);
    expect(moves).toEqual([150,0,150,75,0]);
    expect(result.turns.map(t => t.id)).toEqual(ids(8));
    expect(result.incomplete).toBe(false);
  });

  it('marks a missing stable preload anchor even when the later scan looks continuous', async () => {
    let tails = 0;
    const moves = scrollingBands(150, n => n === 0 && tails === 1 ? message(0)+message(90)+band(2,2) : band(n/75*2), n => {
      if (n === 150) tails++;
      return n;
    });
    const result = await read(doubao);
    expect(moves).toEqual([150,0,150,75,0]);
    expect(result.turns.map(t => t.id)).toEqual(ids(8));
    expect(result.incomplete).toBe(true);
  });

  it('aborts in the preload phase when permission is revoked', async () => {
    const moves = scrollingBands(150, n => band(n/75*2));
    await expect(read(doubao, async () => moves.length < 2)).rejects.toThrow('cancelled');
    expect(moves).toEqual([150,0]);
  });

  it('cannot bypass a cancellation by retrying a detached band', async () => {
    const moves = scrollingBands(150, n => n === 150 ? band(6) : band(0));
    await expect(read(doubao, async () => moves.length < 5)).rejects.toThrow('cancelled');
  });
});
