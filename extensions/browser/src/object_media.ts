import type { ObjectEvents, View } from './object_events';
import type { Session } from './feed';
import { objectIdentity } from './object_semantics';

const SIGNALS = ['playing', 'timeupdate', 'seeking', 'seeked', 'pause', 'waiting', 'ended', 'emptied', 'ratechange'];
interface Sample {
  view: View; start: number; at: number; pos: number; wall: number; played: number; duration: number;
}

// Count only intervals bracketed by advancing media clocks. A seek, stalled
// clock, missed sample, or suspended renderer breaks the interval.
export function advance(wall: number, delta: number, rate: number) {
  if (![wall, delta, rate].every(Number.isFinite) || wall <= 0 || wall > 1800 || rate <= 0 ||
      rate > 16 || delta <= 0 || delta > wall * rate + 125) return null;
  return { wall: Math.min(wall, delta / rate), played: delta };
}

export class MediaObserver {
  private samples = new Map<HTMLMediaElement, Sample>();

  constructor(private session: Session, private events: ObjectEvents,
              private onObject: (el: Element, now: number) => View | undefined) {
    for (const type of SIGNALS) document.addEventListener(type, this.signal, true);
  }

  private signal = (ev: Event) => {
    const el = ev.target;
    if (!ev.isTrusted || !(el instanceof HTMLMediaElement) || !this.session.active()) return;
    const now = Date.now();
    const prev = this.samples.get(el);
    const identity = prev && objectIdentity(el);
    if (prev && !identity) {
      this.samples.delete(el);
      return;
    }
    if (el.seeking || ['emptied', 'seeking', 'waiting', 'ratechange'].includes(ev.type) ||
        (prev && prev.view.item.ref !== identity)) {
      this.finish(el);
      return;
    }
    const pos = el.currentTime * 1000;
    const stop = el.paused || el.ended;
    if (!prev) {
      if (stop || this.samples.size >= 8 || !Number.isFinite(pos)) return;
      const view = this.onObject(el, now);
      if (view) this.samples.set(el, { view, start: now, at: now, pos, wall: 0, played: 0,
        duration: Math.round(el.duration * 1000) });
      return;
    }
    const step = advance(now - prev.at, pos - prev.pos, el.playbackRate);
    if (step) {
      prev.wall += step.wall;
      prev.played += step.played;
    }
    prev.at = now;
    prev.pos = pos;
    if (stop || now - prev.start >= 30_000) {
      this.finish(el);
      // The checkpoint ends one segment and starts the next from the same
      // clock sample. Waiting for another timeupdate would silently lose time.
      if (!stop) this.samples.set(el, { ...prev, start: now, wall: 0, played: 0,
        duration: Math.round(el.duration * 1000) });
    }
  };

  private finish(el: HTMLMediaElement) {
    const p = this.samples.get(el);
    this.samples.delete(el);
    if (p && p.wall > 0) this.events.media(p.view, p.start, p.at, p.wall, p.played, p.duration);
  }

  checkpoint() {
    for (const el of this.samples.keys()) if (!el.isConnected) this.finish(el);
  }

  close(discard: boolean) {
    for (const type of SIGNALS) document.removeEventListener(type, this.signal, true);
    if (!discard) for (const el of this.samples.keys()) this.finish(el);
    this.samples.clear();
  }
}
