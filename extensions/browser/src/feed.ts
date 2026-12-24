import { isExcludedContentNode, isExcludedInteractionNode } from './extractor';
import { matchesPath, type FeedRecipe } from './feed_recipe';
import { canonicalizeUrl, containsInlineSecret, redactInlineSecrets, stableShortHash } from './sanitizer';
import { captureContext } from './page_evidence';
import { readingLength } from './reading';
import type { BrowserRawEvent, Reaction } from './types';

type Item = { ref: string; url: string; text: string; truncated: boolean; author: string; published?: number };
type Candidate = { url: string; start: number; timer: number };
type Exposure = { item: Item; observedAt: number; start: number; seq: number; last: number; engaged: boolean };
type Pending = { viewSeq?: number; item: Item; el: Element; at: number; action: Reaction; after: string; before: string;
  observed?: number; timer: number };
export type Session = { url: string; visit: string; seq: () => number; dwell: () => number;
  active: () => boolean; emit: (event: BrowserRawEvent) => void };
const DWELL_MS = 750;
const REVERSE = { like: 'unlike', save: 'unsave', repost: 'unrepost' } as const;

export function inView(entry: Pick<IntersectionObserverEntry,
    'boundingClientRect' | 'intersectionRect' | 'rootBounds' | 'isIntersecting'>) {
  const b = entry.boundingClientRect, r = entry.intersectionRect, root = entry.rootBounds;
  return entry.isIntersecting && b.width > 0 && b.height > 0 &&
    r.width >= 0.5 * Math.min(b.width, root?.width || b.width) &&
    r.height >= 0.5 * Math.min(b.height, root?.height || b.height);
}

// Read scoped, rendered text nodes only. Avoid collecting nested cards, hidden
// payloads, input values, quoted posts or action labels as part of this post.
function visibleText(root: Element | null, card: string, cap: number) {
  if (!root || isExcludedContentNode(root)) return '';
  const owner = root.closest(card);
  const nodes = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  let text = '';
  for (let n = nodes.nextNode(), i = 0; n && i < 300; n = nodes.nextNode(), i++) {
    const el = n.parentElement;
    if (!el || el.closest(card) !== owner ||
        el.closest('button,[role=button],form,[contenteditable],textarea') ||
        isExcludedContentNode(n)) continue;
    text += (n.textContent ?? '').slice(0, cap + 1 - text.length);
    if (text.length > cap) break;
  }
  return text.replace(/\s+/g, ' ').trim();
}

function permalink(el: Element, rule: FeedRecipe): URL | null {
  const a = el.querySelector('a[href] time')?.closest('a');
  if (!a || a.closest(rule.card) !== el) return null;
  try {
    const u = new URL(a.getAttribute('href')!, location.href);
    if (u.origin !== location.origin || u.username || u.password ||
        !matchesPath(u.pathname, rule.permalink) ||
        (rule.permalink.startsWith('/:user') && rule.exclude.includes(u.pathname.split('/')[1].toLowerCase()))) return null;
    return u;
  } catch { return null; }
}

export function readItem(el: Element, rule: FeedRecipe): Item | null {
  if (!el.closest(rule.root) || el.parentElement?.closest(rule.card) ||
      el.closest('form,[role=dialog],[contenteditable]') || isExcludedContentNode(el)) return null;
  const u = permalink(el, rule);
  if (!u) return null;
  const url = canonicalizeUrl(u.origin + u.pathname);
  if (containsInlineSecret(url)) return null;
  const time = Date.parse(el.querySelector('a[href] time')?.getAttribute('datetime') || '');
  const body = el.querySelector(rule.text);
  const raw = visibleText(body?.closest(rule.card) === el ? body : null, rule.card, 4096);
  const by = el.querySelector(rule.author);
  const author = visibleText(by?.closest(rule.card) === el ? by.querySelector('a') ?? by : null, rule.card, 96);
  return {
    ref: stableShortHash(url), url, text: redactInlineSecrets(raw).slice(0, 4096),
    truncated: raw.length > 4096, author: redactInlineSecrets(author).slice(0, 96),
    ...(Number.isSafeInteger(time) && time > 0 ? { published: time } : {}),
  };
}

/** Selection and copy in a scoped feed must stay inside one public item.
 * An open drawer, private conversation, editor or a selection spanning multiple
 * cards is never a post excerpt. */
export function isFeedSelection(sel: Selection | null, rule: FeedRecipe) {
  if (!sel || sel.rangeCount !== 1 || sel.isCollapsed) return false;
  const node = sel.getRangeAt(0).commonAncestorContainer;
  const el = node instanceof Element ? node : node.parentElement;
  const body = el?.closest(rule.text);
  const card = body?.closest(rule.card);
  return !!card && card === el?.closest(rule.card) && !!readItem(card, rule);
}

/** A visibility interval is scoped to a card's immutable permalink and visit.
 * A virtual list can reuse the same element for a different post. */
export class FeedObserver {
  private visible = new Map<Element, Exposure>();
  private candidates = new Map<Element, Candidate>();
  // Intersection callbacks do not refire when a previously empty skeleton
  // hydrates in place. Remember eligibility without retaining detached cards.
  private eligible = new WeakSet<Element>();
  private pending = new Map<string, Pending>();
  private io: IntersectionObserver;
  private mutation: MutationObserver;
  private stopped = false;

  constructor(private rule: FeedRecipe, private session: Session) {
    this.io = new IntersectionObserver(entries => {
      if (this.stopped || !session.active()) return;
      for (const entry of entries) {
        const el = entry.target;
        if (el.isConnected && el.matches(this.rule.card) && inView(entry)) {
          this.eligible.add(el);
          this.start(el);
        } else {
          this.eligible.delete(el);
          this.finish(el);
        }
      }
    }, { threshold: [0, .05, .1, .15, .2, .25, .3, .4, .5, .6, .75, 1] });
    this.mutation = new MutationObserver(records => this.update(records));
    this.mutation.observe(document.body, {
      childList: true, subtree: true, attributes: true,
      attributeFilter: ['href', 'data-testid', 'aria-hidden', 'hidden', 'aria-pressed'],
    });
    this.observe(document.body, true);
  }

  private observe(root: Element, add: boolean) {
    const apply = (el: Element) => {
      if (add) this.io.observe(el);
      else {
        this.eligible.delete(el);
        this.io.unobserve(el);
        this.finish(el);
      }
    };
    if (root.matches(this.rule.card)) apply(root);
    if (root.childElementCount) for (const el of root.querySelectorAll(this.rule.card)) apply(el);
  }

  private update(records: MutationRecord[]) {
    if (this.stopped || !this.session.active()) return;
    const changed = new Set<Element>();
    for (const rec of records) {
      const node = rec.target;
      if (!(node instanceof Element)) continue;
      if (rec.type === 'childList' && rec.removedNodes.length <= 1 && rec.addedNodes.length <= 1
          && !(rec.addedNodes[0] instanceof Element) && !(rec.removedNodes[0] instanceof Element)
          && !node.closest(this.rule.text)) continue; // Timestamps, counters, animation labels.
      if (this.eligible.has(node) && !node.matches(this.rule.card)) {
        this.eligible.delete(node);
        this.io.unobserve(node);
        this.finish(node);
      }
      const card = node.closest(this.rule.card);
      if (card) {
        if (this.eligible.has(card) || this.pending.size) changed.add(card);
        else if (card === node && rec.type === 'attributes') this.io.observe(card);
      } else if (rec.type === 'attributes' && (rec.attributeName === 'hidden' ||
          rec.attributeName === 'aria-hidden')) {
        for (const el of node.querySelectorAll(this.rule.card)) {
          if (this.eligible.has(el)) changed.add(el);
        }
      }
      if (rec.type === 'childList') {
        for (const n of rec.removedNodes) if (n instanceof Element) this.observe(n, false);
        for (const n of rec.addedNodes) if (n instanceof Element && n.isConnected) this.observe(n, true);
      }
    }
    for (const el of changed) {
      const old = this.visible.get(el);
      const candidate = this.candidates.get(el);
      if (!el.isConnected) continue;
      const url = permalink(el, this.rule);
      const current = url && canonicalizeUrl(url.origin + url.pathname);
      if ((old || candidate) && (current !== (old?.item.url ?? candidate?.url) ||
          el.closest('[hidden],[aria-hidden=true]'))) {
        this.finish(el);
        this.eligible.delete(el);
        this.io.unobserve(el);
        this.io.observe(el);
        continue;
      }
      if (!old && !candidate && this.eligible.has(el)) this.start(el);
      if (old && !old.item.text) {
        const snapshot = readItem(el, this.rule);
        if (snapshot?.text) {
          old.item = snapshot;
          old.observedAt = Date.now();
        }
      }
      if (current && this.pending.size) this.checkTransitions(el, stableShortHash(current));
    }
  }

  private start(el: Element) {
    if (this.visible.has(el) || this.candidates.has(el)) return;
    const u = permalink(el, this.rule);
    if (!u) return;
    // Do not traverse text or force style resolution for cards that fly by.
    // Recheck the identity before a delayed read of a virtual list.
    const url = canonicalizeUrl(u.origin + u.pathname);
    const timer = window.setTimeout(() => { this.materialize(el); }, 500);
    this.candidates.set(el, { url, start: Date.now(), timer });
  }

  private materialize(el: Element) {
    const pending = this.candidates.get(el);
    if (!pending) return this.visible.get(el);
    window.clearTimeout(pending.timer);
    this.candidates.delete(el);
    if (!el.isConnected || this.stopped || !this.session.active()) return;
    const item = readItem(el, this.rule);
    if (!item || item.url !== pending.url) return;
    const { start } = pending;
    const view = { item, start, observedAt: Date.now(), seq: this.session.seq(), last: start, engaged: false };
    this.visible.set(el, view);
    return view;
  }

  private event(item: Item, start: number, end: number, suffix: string, kind: 'feed_view' | 'feed_reaction'): BrowserRawEvent {
    const { visit, url, seq, dwell } = this.session;
    const parent = 'mv3:' + visit;
    const norm = canonicalizeUrl(url).split('?')[0];
    return {
      kind, source: 'browser', actor: 'self', t_start: start, t_end: Math.max(start, end),
      content: { title: '', text: '', url: norm, url_norm: norm },
      context: {
        ...captureContext(url, visit, seq()), parent_source_id: parent, item_ref: item.ref,
        item_url: item.url, dwell_ms: Math.round(dwell()), scroll_depth: 0, word_count: 0,
        curation_tier: 'raw', content_source: 'none',
      },
      privacy: { tier: 'local_only' },
      provenance: { connector: 'browser-mv3', locator: norm, source_id: parent + suffix },
    };
  }

  private publish(v: Exposure, now: number) {
    if (now <= v.last || (now - v.start < DWELL_MS && !v.engaged)) return;
    const { item } = v;
    const event = this.event(item, v.start, now, '#view-' + v.seq, 'feed_view');
    const size = readingLength(item.text);
    Object.assign(event.context, {
      item_visible_ms: now - v.start, ...size, word_count: size.han_chars + size.latin_words,
      item_published_at_ms: item.published, content_observed_at_ms: v.observedAt,
      content_source: item.text ? 'dom' : 'none', truncated: item.truncated,
    });
    Object.assign(event.content, { text: item.text, author: item.author });
    this.session.emit(event);
    v.last = now;
  }

  private finish(el: Element, now = Date.now()) {
    const pending = this.candidates.get(el);
    if (pending) {
      window.clearTimeout(pending.timer);
      this.candidates.delete(el);
    }
    const v = this.visible.get(el);
    if (v) this.publish(v, now);
    this.visible.delete(el);
  }

  checkpoint(at: number) {
    for (const view of this.visible.values()) {
      if (at - view.last >= 60_000) this.publish(view, at);
    }
  }

  // Invoked synchronously from the capture phase, before a site's handler.
  intent(target: Element, trusted: boolean): { ref: string; seq?: number } | undefined {
    if (!trusted || this.stopped || !this.session.active() || isExcludedInteractionNode(target)) return;
    const el = target.closest(this.rule.card);
    if (!el) return;
    // A user may click the edge of a post before half of it is on screen.
    // Keep that action, without inventing a qualifying visibility interval.
    const view = this.materialize(el);
    const item = view?.item ?? readItem(el, this.rule);
    if (!item) return;
    const current = permalink(el, this.rule);
    if (!current || canonicalizeUrl(current.origin + current.pathname) !== item.url) return;
    if (view) view.engaged = true;
    for (const [name, pair] of Object.entries(this.rule.controls)) {
      if (!pair) continue;
      const index = pair.findIndex(sel => target.closest(sel)?.closest(this.rule.card) === el);
      if (index < 0) continue;
      const action = index === 0 ? name as Reaction : REVERSE[name as keyof typeof REVERSE];
      const key = item.ref + ':' + name;
      this.resolve(key, true);
      const pending = { action, item, el, viewSeq: view?.seq, at: Date.now(), before: pair[index], after: pair[1 - index],
        timer: window.setTimeout(() => this.resolve(key, true), 5000) };
      this.pending.set(key, pending);
      break;
    }
    return { ref: item.ref, seq: view?.seq };
  }

  private control(el: Element, selector: string) {
    const found = el.querySelector(selector);
    return found && found.closest(this.rule.card) === el && !isExcludedInteractionNode(found);
  }

  private checkTransitions(el: Element, ref: string) {
    for (const [key, p] of this.pending) {
      if (p.el !== el || p.item.ref !== ref) continue;
      if (p.observed) {
        if (this.control(el, p.before)) {
          window.clearTimeout(p.timer);
          this.pending.delete(key);
        }
        continue;
      }
      if (this.control(el, p.after) && !this.control(el, p.before)) {
        p.observed = Date.now();
        window.clearTimeout(p.timer);
        p.timer = window.setTimeout(() => this.resolve(key, false), 650);
      }
    }
  }

  private resolve(key: string, immediate: boolean) {
    const p = this.pending.get(key);
    if (!p) return;
    this.pending.delete(key);
    window.clearTimeout(p.timer);
    if (!p.observed || !this.session.active() || (!immediate && Date.now() - p.observed < 600)) return;
    const url = p.el.isConnected && permalink(p.el, this.rule);
    if (!url || canonicalizeUrl(url.origin + url.pathname) !== p.item.url ||
        !this.control(p.el, p.after) || this.control(p.el, p.before)) return;
    const event = this.event(p.item, p.at, p.observed, '#reaction-' + this.session.seq(), 'feed_reaction');
    if (p.viewSeq) event.context.view_seq = p.viewSeq;
    event.context.reaction = p.action;
    event.context.reaction_evidence = 'ui_transition';
    this.session.emit(event);
  }

  close(now = Date.now()) {
    this.stopped = true;
    this.io.disconnect();
    this.mutation.disconnect();
    for (const p of this.pending.values()) window.clearTimeout(p.timer);
    this.pending.clear();
    for (const { timer } of this.candidates.values()) window.clearTimeout(timer);
    this.candidates.clear();
    for (const el of this.visible.keys()) this.finish(el, now);
  }
}
