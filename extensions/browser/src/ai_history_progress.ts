import { HISTORY_MAX_CHARS, HISTORY_MAX_TURNS, type AiPage, type AiTurn } from './ai_sites';

// Renew only on a new high-water mark. A repainted spinner, an oscillating
// viewport or revisiting the same rows cannot keep a read alive indefinitely.
export class HistoryProgress {
  private readonly started = Date.now();
  private advanced = this.started;
  private rows = 0;
  private distance = 0;

  record(count: number, distanceFromBottom: number) {
    if (count > this.rows || distanceFromBottom > this.distance + 1) {
      this.advanced = Date.now();
      this.rows = Math.max(this.rows, count);
      this.distance = Math.max(this.distance, distanceFromBottom);
    }
  }

  // A single transition from preload to collection. Never reset started.
  beginScan() {
    this.advanced = Date.now();
    this.rows = 0;
    this.distance = 0;
  }

  expired() {
    return Date.now() - this.advanced >= 45_000 || Date.now() - this.started >= 30 * 60_000;
  }
}

export function historyFits(turns: AiTurn[]) {
  return turns.length <= HISTORY_MAX_TURNS && turns.reduce((size, t) => size + t.text.length, 0) <= HISTORY_MAX_CHARS;
}

// Only a size limit may fall back to a previously verified portion. Account,
// route and permission failures must propagate, even on the last window.
export function historyWindow(read: () => AiPage | null, hasPartial: boolean) {
  try { return read(); }
  catch (e) {
    if (hasPartial && e instanceof Error && e.message === 'limit') return undefined;
    throw e;
  }
}

export function mergeTurnTime(turn: AiTurn, other: AiTurn): AiTurn {
  const result = {...turn};
  if (turn.time_conflict || other.time_conflict ||
      (turn.at && other.at && Math.abs(turn.at - other.at) > 1000)) {
    delete result.at;
    delete result.time_source;
    result.time_conflict = true;
  } else if (other.at && (!turn.at || (other.time_source === 'dom' && turn.time_source !== 'dom'))) {
    result.at = other.at;
    if (other.time_source) result.time_source = other.time_source;
  }
  return result;
}
