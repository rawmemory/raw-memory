import { afterEach, describe, expect, it, vi } from 'vitest';
import { HistoryProgress, historyFits, historyWindow, mergeTurnTime } from '../src/ai_history_progress';
import { HISTORY_MAX_CHARS, HISTORY_MAX_TURNS, type AiTurn } from '../src/ai_sites';

afterEach(() => vi.useRealTimers());

const turn: AiTurn = {id:'row', role:'user', text:'Question'};

describe('history reader bounds and evidence', () => {
  it('requires new coverage instead of repeated changes in scroll direction', () => {
    vi.useFakeTimers();
    const progress = new HistoryProgress();
    progress.record(4, 150);
    vi.advanceTimersByTime(40_000);
    progress.record(3, 0);
    vi.advanceTimersByTime(5000);
    progress.record(4, 150);
    expect(progress.expired()).toBe(true);
  });

  it('bounds even an endless sequence of new windows', () => {
    vi.useFakeTimers();
    const progress = new HistoryProgress();
    for (let i=0; i<60; i++) {
      expect(progress.expired()).toBe(false);
      if (i === 40) progress.beginScan();
      progress.record(i+1, i*100);
      vi.advanceTimersByTime(30_000);
    }
    expect(progress.expired()).toBe(true);
  });

  it('checks both cumulative bounds before replacing the last good window', () => {
    const rows = Array(HISTORY_MAX_TURNS).fill(turn);
    expect(historyFits(rows)).toBe(true);
    expect(historyFits([...rows,turn])).toBe(false);
    const full = {...turn,text:'a'.repeat(HISTORY_MAX_CHARS)};
    expect(historyFits([full])).toBe(true);
    expect(historyFits([full,turn])).toBe(false);
  });

  it('handles only explicit size overflows after earlier successful reads', () => {
    const overLimit = () => { throw Error('limit'); };
    expect(historyWindow(overLimit,true)).toBeUndefined();
    expect(() => historyWindow(overLimit,false)).toThrow('limit');
    expect(() => historyWindow(() => { throw Error('changed'); },true)).toThrow('changed');
    expect(historyWindow(() => null,true)).toBeNull();
  });

  it('carries timestamps with their provenance but never reinstates a disputed time', () => {
    const dom = {...turn,at:1700000001000,time_source:'dom' as const};
    const rendered = {...turn,at:1700000000000,time_source:'rendered' as const};
    expect(mergeTurnTime(turn,rendered)).toEqual(rendered);
    expect(mergeTurnTime(rendered,dom)).toEqual(dom);
    expect(mergeTurnTime(dom,rendered)).toEqual(dom);
    const disputed = mergeTurnTime({...dom,at:dom.at+1},rendered);
    expect(disputed).toEqual({...turn,time_conflict:true});
    expect(mergeTurnTime(dom,disputed)).toEqual(disputed);
    expect(mergeTurnTime(disputed,rendered)).toEqual(disputed);
  });
});
