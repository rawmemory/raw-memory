import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { scanOrdered } from '../src/ai_doubao_scan';
import { HistoryProgress } from '../src/ai_history_progress';
import { doubaoOrder } from '../src/ai_metadata';
import type { AiPage, AiTurn } from '../src/ai_sites';

vi.mock('../src/ai_metadata', () => ({doubaoOrder:vi.fn()}));
const order = vi.mocked(doubaoOrder);
const turn = (i: number): AiTurn => ({id:'row'+i, role:i%2 ? 'assistant' : 'user', text:'Repeated'});
const page = (turns: AiTurn[]): AiPage => ({provider:'doubao',session:'fixture',title:'',incomplete:false,turns});

beforeEach(() => {
  vi.useFakeTimers();
  document.body.innerHTML = '<main><section><div class="v_list_row">' +
    '<div data-testid="message_content" data-message-id="row0"></div></div></section></main>';
});
afterEach(() => {
  order.mockReset();
  document.body.replaceChildren();
  vi.useRealTimers();
});

function fixture(total = 240, mounted = 18, reverse = false, snap = false) {
  const host = document.querySelector('section')!;
  const marker = host.querySelector('[data-message-id]')!;
  const extent = (total - 5) * 20;
  let y = reverse ? extent : 0;
  const moves: number[] = [];
  const rows = () => Array.from({length:mounted}, (_,i) => turn(Math.min(total-mounted, Math.floor(y/20))+i));
  const proof = () => ({
    total, positions:new Map(rows().map(t => [t.id!, Number(t.id!.slice(3))])),
  });
  order.mockImplementation(proof);
  Object.defineProperties(host, {
    clientHeight:{value:100}, scrollHeight:{value:extent+100},
    scrollTop:{get:() => y, set:(value:number) => {
      y = snap && !moves.length ? extent : value;
      moves.push(y);
      marker.setAttribute('data-message-id', rows()[0].id!);
    }},
  });
  const read = vi.fn((): AiPage | null => page(rows()));
  const guard = vi.fn(async () => undefined);
  const progress = new HistoryProgress();
  const run = async () => {
    const result = scanOrdered(document,host,read,guard,progress);
    void result.catch(() => null);
    await vi.runAllTimersAsync();
    return result;
  };
  return {host,rows,moves,read,run,guard,proof,progress,marker};
}

describe('ordered virtual transcript', () => {
  it.each([true,false])('covers 2,000 absolutely indexed turns in large bands, reverse=%s', async reverse => {
    const f = fixture(2000,18,reverse);
    const result = await f.run();
    expect(result?.incomplete).toBe(false);
    expect(result?.turns.map(t => t.id)).toEqual(Array.from({length:2000}, (_,i) => 'row'+i));
    expect(f.moves.length).toBeLessThan(140);
    expect(f.guard.mock.calls.length).toBeGreaterThan(f.moves.length);
  });

  it('recovers an unsolicited jump to the tail without skipping the middle', async () => {
    const f = fixture(2000,18,false,true);
    const result = await f.run();
    expect(f.moves.slice(0,3)).toEqual([39900,300,600]);
    expect(result?.turns).toHaveLength(2000);
    expect(result?.incomplete).toBe(false);
  });

  it('bisects missed bands without inventing rows between ordered IDs', async () => {
    const f = fixture(240,6);
    const result = await f.run();
    expect(result?.turns.map(t => t.history_index)).toEqual(Array.from({length:240}, (_,i) => i));
    expect(result?.incomplete).toBe(false);
    expect(f.moves.slice(0,3)).toEqual([300,600,900]);
    expect(f.moves.length).toBeGreaterThan(16);
  });

  it('keeps original absolute positions across an unreadable hole', async () => {
    const f = fixture();
    f.read.mockImplementation(() => page(f.rows().filter(t => t.id !== 'row21')));
    const result = await f.run();
    expect(result?.turns).toHaveLength(239);
    expect(result?.turns[21]).toMatchObject({id:'row22',history_index:22});
    expect(result?.incomplete).toBe(true);
  });

  it('returns to a measured row whose body was missing on the first pass', async () => {
    const f = fixture();
    const rect = (top:number, height:number) => ({top,height,bottom:top+height} as DOMRect);
    f.host.getBoundingClientRect = () => rect(100,100);
    f.marker.closest('.v_list_row')!.getBoundingClientRect = () => rect(170,20);
    let deferred = true;
    f.read.mockImplementation(() => {
      if (f.host.scrollTop === 330) deferred = false;
      return page(f.rows().filter(t => t.id !== 'row15' || !deferred));
    });
    const result = await f.run();
    expect(f.moves).toContain(330);
    expect(result?.turns[15]).toMatchObject({id:'row15',history_index:15});
    expect(result?.incomplete).toBe(false);
  });

  it('refetches a delayed image without replacing the timestamp of its message', async () => {
    const f = fixture();
    const image = document.createElement('img');
    f.marker.append(image);
    const ready = () => !!f.moves.length;
    Object.defineProperty(image, 'complete', {get:ready});
    f.read.mockImplementation(() => page(f.rows().map(t => t.id !== 'row0' ? t : ready()
      ? {...t,attachments:1,images:[{position:1,png:'fixture'}]}
      : {...t,at:1700000000000,time_source:'dom'})));
    const result = await f.run();
    expect(f.moves.at(-1)).toBe(0);
    expect(result?.turns[0]).toMatchObject({id:'row0',history_index:0,at:1700000000000,time_source:'dom',
      attachments:1,images:[{position:1,png:'fixture'}]});
    expect(result?.incomplete).toBe(false);
  });

  it('quarantines a conflicting body while retaining unrelated messages', async () => {
    const f = fixture();
    f.read.mockImplementation(() => page(f.rows().map(t => t.id === 'row15' && f.moves.length
      ? {...t,text:'A different version'} : t)));
    const result = await f.run();
    expect(result?.turns.some(t => t.id === 'row15')).toBe(false);
    expect(result?.turns).toHaveLength(239);
    expect(result?.incomplete).toBe(true);
  });

  it('stops before mixing two versions of a conversation', async () => {
    const f = fixture();
    order.mockImplementation(() => ({...f.proof(),total:f.moves.length ? 241 : 240}));
    const result = await f.run();
    expect(result?.turns).toHaveLength(18);
    expect(result?.incomplete).toBe(true);
  });

  it('rejects cross-band ID reassignment', async () => {
    const f = fixture();
    order.mockImplementation(() => {
      const proof = f.proof();
      if (f.moves.length) proof.positions.set('row15',100);
      return proof;
    });
    const result = await f.run();
    expect(result?.incomplete).toBe(true);
    expect(result?.turns.some(t => t.id === 'row15')).toBe(false);
  });

  it('quarantines a slot reassigned between the two order checks', async () => {
    const f = fixture();
    order.mockImplementation(() => {
      const proof = f.proof();
      if (f.read.mock.calls.length === 2) {
        proof.positions.delete('row15');
        proof.positions.set('unexpected',15);
      }
      return proof;
    });
    const result = await f.run();
    expect(result?.incomplete).toBe(true);
    expect(result?.turns.some(t => t.history_index === 15)).toBe(false);
    expect(result?.turns).toHaveLength(17);
  });

  it.each([199,8001])('returns control without scrolling when the list size is %i', async size => {
    const f = fixture(size);
    expect(await f.run()).toBeUndefined();
    expect(f.moves).toHaveLength(0);
    expect(f.read).not.toHaveBeenCalled();
  });

  it('returns control without a trustworthy initial order', async () => {
    const f = fixture();
    order.mockReturnValue(undefined);
    expect(await f.run()).toBeUndefined();
    expect(f.moves).toHaveLength(0);
  });

  it('preserves a gap when an intermediate read loses its order proof', async () => {
    const f = fixture();
    order.mockImplementation(() => f.moves.length === 2 ? undefined : f.proof());
    const result = await f.run();
    expect(result?.incomplete).toBe(true);
  });

  it('checks authorization after moving and after the last window', async () => {
    const f = fixture();
    f.guard.mockImplementation(async () => {
      if (f.moves.length) throw Error('cancelled');
    });
    await expect(f.run()).rejects.toThrow('cancelled');
    expect(f.read).toHaveBeenCalledTimes(1);
  });

  it('stops when a stalled viewport exhausts the shared deadline', async () => {
    const f = fixture();
    let advanced = false;
    f.guard.mockImplementation(async () => {
      if (!advanced && f.moves.length) {
        advanced = true;
        vi.setSystemTime(Date.now() + 50_000);
      }
    });
    const result = await f.run();
    expect(result?.incomplete).toBe(true);
    expect(result?.turns).toHaveLength(18);
    expect(f.read).toHaveBeenCalledOnce();
  });

  it('rejects a detached surface even when a read would otherwise fall back', async () => {
    const f = fixture();
    f.read.mockImplementation(() => { f.host.remove(); return null; });
    await expect(f.run()).rejects.toThrow('changed');
  });

  it('returns verified partial work on a size limit, while propagating route changes', async () => {
    const f = fixture();
    f.read.mockImplementation(() => {
      if (f.moves.length) throw Error('limit');
      return page(f.rows());
    });
    const result = await f.run();
    expect(result?.incomplete).toBe(true);
    expect(result?.turns).toHaveLength(18);
    f.read.mockImplementation(() => { throw Error('changed'); });
    await expect(f.run()).rejects.toThrow('changed');
  });
});

it('checks a fully mounted list twice and never compacts a blank body into the next position',async()=>{
  const f=fixture(250,250);
  f.read.mockImplementation(()=>page(f.rows().filter(t=>t.id!=='row8')));
  const result=await f.run();
  expect(f.read).toHaveBeenCalledTimes(2);
  expect(result?.incomplete).toBe(true);
  expect(result?.turns).toHaveLength(249);
  expect(result?.turns[8]).toMatchObject({id:'row9',history_index:9});
});
