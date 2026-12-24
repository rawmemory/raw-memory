import { inView, type Session } from './feed';
import { ObjectEvents, type View } from './object_events';
import { MediaObserver } from './object_media';
import { classifyControl, OBJECT_SELECTOR, objectIdentity, objectRoot, resolveObject } from './object_semantics';
import type { Reaction } from './types';

const MIN_VISIBLE = 750;
const MAX_ROOTS = 384;
const MAX_VISIBLE = 24;
const SETTLE_MS = 1250;
const ITEM_ATTRIBUTES = ['data-post-id', 'data-article-id', 'data-comment-id', 'data-item-id',
  'data-product-id', 'itemid', 'itemtype', 'itemprop', 'role'];
const OPPOSITE: Record<Reaction, Reaction> = {
  like: 'unlike', unlike: 'like', save: 'unsave', unsave: 'save', repost: 'unrepost', unrepost: 'repost',
  upvote: 'unupvote', unupvote: 'upvote', downvote: 'undownvote', undownvote: 'downvote',
  follow: 'unfollow', unfollow: 'follow',
};

interface Exposure { start: number; timer?: number; view?: View }
interface Pending {
  root: Element; control: Element; action: Reaction; at: number; view: View;
  watcher: MutationObserver; timer: number; changed?: number; reverted?: boolean; lost?: boolean;
}

// Only one foreground top document can own this observer. Use the existing
// focus / idle / route boundaries and checkpoint clock, never a DOM poller.
export class ObjectObserver {
  private events: ObjectEvents;
  private media: MediaObserver;
  private roots = new Set<Element>();
  private visible = new Map<Element, Exposure>();
  private pending = new Set<Pending>();
  private io: IntersectionObserver;
  private mutations: MutationObserver;
  private dirty = new Map<Element, number>();
  private added = new Set<Element>();
  private batch?: number;
  private stopped = false;
  private overflow = false;
  private overflowTimer?: number;

  constructor(private session: Session) {
    this.events = new ObjectEvents(session);
    this.media = new MediaObserver(session, this.events, (el, now) => this.engage(el, now));
    this.io = new IntersectionObserver(entries => {
      if (this.stopped || !session.active()) return;
      const now = Date.now();
      // Release outgoing slots before admitting new ones at the visibility cap.
      const arrivals: Element[] = [];
      for (const entry of entries) {
        const el = entry.target;
        if (this.roots.has(el) && inView(entry)) arrivals.push(el);
        else this.finish(el, now);
      }
      for (const el of arrivals) this.start(el, now);
    }, { threshold: [0, 0.05, 0.1, 0.25, 0.5, 0.75, 1] });
    this.discover(document.body);
    this.mutations = new MutationObserver(records => this.queue(records));
    this.mutations.observe(document.body, { subtree: true, childList: true, characterData: true, attributes: true,
      attributeFilter: [...ITEM_ATTRIBUTES, 'href', 'data-private', 'aria-hidden', 'hidden'] });
  }

  // Long, non-virtual lists can keep thousands of old rows mounted. Once
  // the IO budget fills, rotate offscreen rows out using sparse hit tests.
  private onScroll = () => {
    if (this.overflowTimer !== undefined) return;
    this.overflowTimer = window.setTimeout(() => {
      this.overflowTimer = undefined;
      if (this.stopped || !this.session.active() || !document.elementFromPoint) return;
      for (const x of [0.25, 0.5, 0.75]) {
        for (let y = 0.1; y < 1; y += 0.2) {
          const el = document.elementFromPoint(innerWidth * x, innerHeight * y)?.closest(OBJECT_SELECTOR);
          if (!el || this.roots.has(el)) continue;
          if (this.roots.size >= MAX_ROOTS) {
            for (const old of this.roots) {
              if (this.visible.has(old)) continue;
              this.io.unobserve(old);
              this.roots.delete(old);
              break;
            }
          }
          this.io.observe(el);
          this.roots.add(el);
        }
      }
    }, 240);
  };

  private enableOverflow() {
    if (!this.overflow) {
      this.overflow = true;
      document.addEventListener('scroll', this.onScroll, { capture: true, passive: true });
    }
    this.onScroll();
  }

  private discover(root: Element) {
    if (!root.isConnected) return;
    if (this.roots.size >= MAX_ROOTS) return this.enableOverflow();
    const watch = (el: Element) => {
      if (this.roots.has(el)) return;
      this.roots.add(el);
      this.io.observe(el);
    };
    if (root.matches(OBJECT_SELECTOR)) watch(root);
    if (!root.firstElementChild) return;
    for (const el of root.querySelectorAll(OBJECT_SELECTOR)) {
      if (this.roots.size >= MAX_ROOTS) return this.enableOverflow();
      watch(el);
    }
  }

  // Hot mutation path: use the root set rather than rerunning the full CSS
  // selector for every changed node. Controls are excluded from card content,
  // and their changes have a separate short-lived action observer.
  private containingRoot(target: Element | null): Element | undefined {
    if (!this.visible.size) return;
    for (let el = target; el; el = el.parentElement) {
      if (this.roots.has(el)) return el;
      if (el.localName === 'button' || el.getAttribute('role') === 'button') return;
    }
  }

  private queue(records: MutationRecord[]) {
    if (this.stopped) return;
    const now = Date.now();
    let removed = false;
    // Queue only changed subtrees. Moving a virtual row 60 times per second
    // must not trigger 60 reads of its layout, text or identity.
    for (let i = 0; i < Math.min(records.length, 128); i++) {
      const r = records[i];
      const target = r.target instanceof Element ? r.target : r.target.parentElement;
      const parent = this.containingRoot(target);
      const active = parent && this.visible.get(parent);
      if (parent && active) {
        if (active.view) {
          if (!this.dirty.has(parent)) this.dirty.set(parent, now);
        } else {
          active.start = now;
          if (active.timer == null) this.sample(parent, active);
        }
      }
      if (r.type === 'childList' && r.removedNodes.length) removed = true;
      if (this.added.size >= 48) { this.enableOverflow(); continue; }
      if (target && r.attributeName && ITEM_ATTRIBUTES.includes(r.attributeName) &&
          !this.roots.has(target) && target.matches(OBJECT_SELECTOR)) {
        // A previously non-semantic placeholder gained its ID or role.
        this.added.add(target);
      }
      if (parent && target === parent && r.addedNodes.length > 1 && r.removedNodes.length) {
        // Recycled rows replace the whole card. Keep just its current root,
        // never a queue of the discarded child elements from every revision.
        this.added.add(parent);
        continue;
      }
      for (const el of r.addedNodes) {
        if (this.added.size >= 48) { this.enableOverflow(); break; }
        if (el instanceof Element) this.added.add(el);
      }
    }
    if (this.batch !== undefined || (!removed && !this.dirty.size && !this.added.size)) return;
    this.batch = window.setTimeout(() => {
      this.batch = undefined;
      if (this.stopped || !this.session.active()) return;
      const at = Date.now();
      for (const el of this.roots) {
        if (el.isConnected) continue;
        this.io.unobserve(el);
        this.roots.delete(el);
        this.finish(el, at);
      }
      for (const [el, firstChange] of this.dirty) {
        const v = this.visible.get(el)?.view;
        if (v && objectIdentity(el) !== v.item.ref) {
          this.finish(el, firstChange);
          this.start(el, at);
        }
      }
      for (const el of this.added) this.discover(el);
      this.added.clear();
      this.dirty.clear();
    }, 120);
  }

  private start(el: Element, now: number) {
    if (this.visible.has(el) || this.visible.size >= MAX_VISIBLE || !el.isConnected) return;
    const p: Exposure = { start: now };
    this.visible.set(el, p);
    this.sample(el, p);
  }

  private sample(el: Element, p: Exposure) {
    p.timer = window.setTimeout(() => {
      p.timer = undefined;
      if (this.stopped || !this.session.active() || this.visible.get(el) !== p) return;
      if (Date.now() - p.start < MIN_VISIBLE) {
        this.sample(el, p);
        return;
      }
      const item = resolveObject(el);
      if (item) p.view = { item, seq: this.session.seq(), start: p.start, sampled: Date.now() };
    }, Math.max(0, p.start + MIN_VISIBLE - Date.now()));
  }

  private finish(el: Element, now: number) {
    const p = this.visible.get(el);
    if (!p) return;
    window.clearTimeout(p.timer);
    if (p.view) this.events.view(p.view, now);
    this.visible.delete(el);
    this.dirty.delete(el);
  }

  // A click can arrive before the first visibility sample. Keep its target
  // with 0 ms in that case, without inventing time spent reading.
  private engage(el: Element, now: number) {
    const item = resolveObject(el);
    if (!item) return;
    const p = this.visible.get(el);
    // Content may hydrate after the first passive sample. Preserve the old
    // evidence and link this click to the content rendered at click time.
    const previous = p?.view?.item;
    const same = p && (!previous || (previous.ref === item.ref && previous.type === item.type &&
      previous.text === item.text && previous.title === item.title && previous.author === item.author &&
      previous.published === item.published));
    if (p && !same) this.finish(el, this.dirty.get(el) ?? now);
    const v = same && p.view ? p.view :
      { item, seq: this.session.seq(), start: same ? p.start : now, sampled: now };
    if (p) {
      window.clearTimeout(p.timer);
      this.visible.set(el, { start: v.start, view: v });
    }
    if (v.last == null) this.events.view(v, now);
    return v;
  }

  intent(control: Element, link: boolean, primary: boolean) {
    if (this.stopped || !this.session.active()) return;
    const label = primary ? classifyControl(control) : null;
    if (!link && !label) return;
    const root = objectRoot(control);
    if (!root) return;
    const now = Date.now();
    const view = this.engage(root, now);
    if (!view) return;
    if (label && this.pending.size < 8) {
      // A second deliberate toggle ends the first observation window.
      for (const p of this.pending) {
        if (p.root === root && (p.control === control || OPPOSITE[p.action] === label.action)) {
          this.settle(p, now, true);
        }
      }
      const watcher = new MutationObserver(records => {
        if (!root.contains(control) || control.hasAttribute('aria-labelledby') || records.some(r =>
          control.contains(r.target) || (r.attributeName && (r.attributeName === 'href' || ITEM_ATTRIBUTES.includes(r.attributeName)))
        )) this.check(p);
      });
      const p: Pending = { root, control, action: label.action, at: now, view, watcher,
        timer: window.setTimeout(() => this.settle(p, Date.now()), SETTLE_MS) };
      this.pending.add(p);
      watcher.observe(root, { subtree: true, childList: true, characterData: true, attributes: true,
        attributeFilter: [...ITEM_ATTRIBUTES, 'href', 'aria-pressed', 'aria-checked', 'aria-label',
          'aria-labelledby', 'data-state', 'title', 'disabled', 'aria-disabled', 'hidden', 'aria-hidden'] });
    }
    return { ref: view.item.ref, seq: view.seq };
  }

  private check(p: Pending) {
    if (p.lost || !this.pending.has(p)) return;
    if (!this.session.active() || objectIdentity(p.root) !== p.view.item.ref) {
      p.lost = true;
      p.watcher.disconnect();
      return;
    }
    const mounted = p.root.contains(p.control);
    let label = mounted && objectRoot(p.control) === p.root ? classifyControl(p.control) : null;
    if (!mounted && !p.control.isConnected) {
      // Re-rendered buttons are usable only if the matching control is unique
      // and still belongs to the same card, not a child comment.
      const buttons = p.root.querySelectorAll('button,[role=button],[role=switch],[role=checkbox]');
      if (buttons.length > 32) { p.changed = undefined; return; }
      for (const b of buttons) {
        const candidate = classifyControl(b);
        if (!candidate || (candidate.action !== p.action && candidate.action !== OPPOSITE[p.action])
            || objectRoot(b) !== p.root) continue;
        if (label) { p.changed = undefined; return; }
        label = candidate;
      }
    }
    if (label?.action === OPPOSITE[p.action]) {
      p.changed ??= Date.now();
      p.reverted = false;
    } else {
      if (label?.action === p.action && p.changed != null) p.reverted = true;
      // Never count time spent hidden, disabled or ambiguous as stable.
      p.changed = undefined;
    }
    return label;
  }

  private settle(p: Pending, now: number, nextToggle = false, interrupted = false) {
    const end = interrupted ? null : this.check(p);
    p.watcher.disconnect();
    window.clearTimeout(p.timer);
    this.pending.delete(p);
    const stable = end?.action === OPPOSITE[p.action] && p.changed != null && (now - p.changed >= 350 || nextToggle);
    this.events.action(p.view, p.at, now, p.action, stable ? 'ui_transition' :
      (end?.action === p.action && p.reverted ? 'rolled_back' : 'unconfirmed'));
  }

  checkpoint(now: number) {
    this.media.checkpoint();
    for (const [el, p] of this.visible) {
      if (!el.isConnected) this.finish(el, now);
      else if (p.view && now - (p.view.last ?? p.start) >= 30_000) this.events.view(p.view, now);
    }
  }

  close(now: number, discard = false) {
    this.stopped = true;
    this.io.disconnect();
    this.mutations.disconnect();
    window.clearTimeout(this.batch);
    window.clearTimeout(this.overflowTimer);
    if (this.overflow) document.removeEventListener('scroll', this.onScroll, true);
    this.media.close(discard);
    for (const p of this.pending) {
      if (!discard) this.settle(p, now, false, true);
      else { p.watcher.disconnect(); window.clearTimeout(p.timer); }
    }
    for (const [el, p] of this.visible) {
      if (discard) window.clearTimeout(p.timer);
      else this.finish(el, now);
    }
    this.pending.clear();
    this.visible.clear();
    this.roots.clear();
    this.dirty.clear();
    this.added.clear();
  }
}
