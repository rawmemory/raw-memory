import { observationPrivacy } from './observation_privacy';
import { isExcludedContentNode, isExcludedInteractionNode } from './extractor';
import { feedControl, feedOwner, type FeedControl } from './feed_controls';
import { matchesPath, type FeedRecipe } from './feed_recipe';
import { canonicalizeUrl, containsInlineSecret, redactInlineSecrets, stableShortHash } from './sanitizer';
import { captureContext } from './page_evidence';
import { readingLength } from './reading';
import type { BrowserRawEvent } from './types';

type Item = { ref: string; url: string; text: string; truncated: boolean; author: string; published?: number };
type Candidate = { url: string; start: number; timer: number };
type Exposure = { item: Item; observedAt: number; start: number; seq: number; last: number; engaged: boolean; dirty?: boolean };
type Pending = { viewSeq: number; item: Item; el: Element; at: number; control: FeedControl;
  observed?: number; timer: number; watcher: MutationObserver };
export type Session = { url: string; visit: string; seq: () => number; dwell: () => number;
  active: () => boolean; emit: (event: BrowserRawEvent) => void };
const DWELL_MS = 750;
const MAX_CARDS = 384;
const MAX_VISIBLE = 24;

export function inView(entry: Pick<IntersectionObserverEntry,
    'boundingClientRect' | 'intersectionRect' | 'rootBounds' | 'isIntersecting'>) {
  const b = entry.boundingClientRect, r = entry.intersectionRect, root = entry.rootBounds;
  return entry.isIntersecting && b.width > 0 && b.height > 0 &&
    r.width >= 0.5 * Math.min(b.width, root?.width || b.width) &&
    r.height >= 0.5 * Math.min(b.height, root?.height || b.height);
}

// Read scoped, rendered text nodes only. Avoid collecting nested cards, hidden
// payloads, input values, quoted posts or action labels as part of this post.
function visibleText(root: Element | null, rule: FeedRecipe, cap: number) {
  if (!root || isExcludedContentNode(root)) return '';
  const owner = root.closest(rule.card);
  const nodes = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  let text = '';
  for (let n = nodes.nextNode(), i = 0; n && i < 300; n = nodes.nextNode(), i++) {
    const el = n.parentElement;
    if (!el || (el !== root && feedOwner(el, rule) !== owner) ||
        el.closest('button,[role=button],textarea') || isExcludedContentNode(n)) continue;
    text += (n as Text).substringData(0, cap + 1 - text.length);
    if (text.length > cap) break;
  }
  return text.replace(/\s+/g, ' ').trim();
}

function permalink(el: Element, rule: FeedRecipe): URL | null {
  // Only a configured card link, an owned timestamp or a unique detail
  // surface can identify the post. Never take an arbitrary link in its body.
  const explicit = rule.detailCard && el.matches(rule.detailCard);
  // A detail overlay can leave the entire feed intersecting the viewport.
  // Reject covered cards for both impressions and direct interactions.
  if (rule.detailCard && !explicit && matchesPath(location.pathname, rule.permalink)) return null;
  if (explicit) {
    if (!matchesPath(location.pathname, rule.permalink)) return null;
    // SPA navigation can update the URL before mounting the corresponding post.
    // If present, every configured ID must agree with the active detail route.
    if (rule.detailIdAttribute) {
      const id = location.pathname.replace(/\/$/, '').split('/').at(-1);
      for (const node of [el, el.parentElement]) {
        const bound = node?.getAttribute(rule.detailIdAttribute);
        if (bound != null && bound !== id) return null;
      }
    }
    const details = document.querySelectorAll(rule.detailCard!);
    // An outgoing copy can remain mounted while the next detail loads.
    // Never guess which of two rendered cards belongs to the current route.
    if (details.length > 6 || (details.length > 1 && [...details].some(
      other => other !== el && !isExcludedContentNode(other)))) return null;
  }
  const urls = new Set<string>();
  if (explicit) urls.add(location.href);
  else {
    const nodes = el.querySelectorAll(rule.link ?? 'a[href] time,a[rel~=bookmark]');
    if (nodes.length > 24) return null;
    for (const n of nodes) {
      const link = n.closest('a[href]');
      if (!link || feedOwner(link, rule) !== el) continue;
      urls.add(link.getAttribute('href')!);
    }
    if (rule.link && el.hasAttribute('permalink')) urls.add(el.getAttribute('permalink')!);
  }
  let found: URL | null = null;
  for (const raw of urls) {
    try {
      if (!raw || raw.length > 4096) return null;
      const u = new URL(raw, location.href);
      if (u.origin !== location.origin || u.username || u.password ||
          !matchesPath(u.pathname, rule.permalink) ||
          (rule.permalink.startsWith('/:user') && rule.exclude.includes(u.pathname.split('/')[1].toLowerCase()))) return null;
      if (found && found.pathname.replace(/\/$/, '') !== u.pathname.replace(/\/$/, '')) return null;
      found = u;
    } catch { return null; }
  }
  return found;
}

// A menu may outlive the post under the pointer in a virtual list. Bind its
// identity without extracting text until the owner actually chooses Note.
export function feedItemUrl(el: Element, rule: FeedRecipe): string | null {
  const u = permalink(el, rule);
  return u ? canonicalizeUrl(u.origin + u.pathname) : null;
}

export function readItem(el: Element, rule: FeedRecipe): Item | null {
  if (feedOwner(el, rule) !== el || isExcludedContentNode(el)) return null;
  const url = feedItemUrl(el, rule);
  if (!url || url.length > 2048 || containsInlineSecret(url) || url.includes('[REDACTED]')) return null;
  const time = Date.parse(el.querySelector('a[href] time')?.getAttribute('datetime') || '');
  let raw = '';
  for (const sel of rule.text.split(',')) {
    const bodies = el.querySelectorAll(sel);
    for (let i = 0; i < Math.min(bodies.length, 6); i++) {
      const body = bodies[i];
      if (feedOwner(body, rule) !== el || body.parentElement?.closest(rule.text)) continue;
      const fragment = visibleText(body, rule, 4096 - raw.length);
      if (!fragment) continue;
      raw += (raw ? ' ' : '') + fragment;
      break;
    }
    if (raw.length > 4096) break;
  }
  let author = '';
  // Responsive cards can keep a hidden header before the visible one.
  const authors = el.querySelectorAll(rule.author);
  for (let i = 0; i < Math.min(authors.length, 6); i++) {
    const by = authors[i];
    if (!by || feedOwner(by, rule) !== el) continue;
    const name = by.querySelector('a') ?? by;
    if (feedOwner(name, rule) !== el) continue;
    author = visibleText(name, rule, 96);
    if (author) break;
  }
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

// Intersection geometry alone counts cards underneath opaque panels. Only
// hit-test settled cards. Never inspect the overlay or enumerate its contents.
function exposed(el: Element) {
  if (!document.elementFromPoint || !window.IntersectionObserverEntry) return true;
  const rect = el.getBoundingClientRect();
  if (!rect.width || !rect.height) return false;
  const left = Math.max(rect.left, 0), right = Math.min(rect.right, innerWidth);
  const top = Math.max(rect.top, 0), bottom = Math.min(rect.bottom, innerHeight);
  if (right <= left || bottom <= top) return false;
  for (const fraction of [.5, .25, .75]) {
    const hit = document.elementFromPoint(left + fraction * (right - left), top + fraction * (bottom - top));
    if (hit && el.contains(hit)) return true;
  }
  return false;
}

/** A visibility interval is scoped to a card's immutable permalink and visit.
 * A virtual list can reuse the same element for a different post. */
export class FeedObserver {
  private roots = new Set<Element>();
  private edge = new WeakMap<Element, Exposure>();
  private overflowTimer?: number;
  private hydrationTimer?: number;
  private overflow = false;
  private visible = new Map<Element, Exposure>();
  private candidates = new Map<Element, Candidate>();
  // Intersection callbacks do not refire when a previously empty skeleton
  // hydrates in place. All sets are bounded by the observed root budget.
  private eligible = new Set<Element>();
  private covered = new Set<Element>();
  private oversized = new Set<Element>();
  private pending = new Map<string, Pending>();
  private io: IntersectionObserver;
  private mutation: MutationObserver;
  private stopped = false;
  private readonly observedCard: string;
  private readonly textTargets: string;

  constructor(private rule: FeedRecipe, private session: Session) {
    // Only observe the overlay on detail routes, even if the underlying list
    // already fills the observer budget. Route changes start a new session.
    this.observedCard = rule.detailCard && matchesPath(new URL(session.url).pathname, rule.permalink)
      ? rule.detailCard : rule.card;
    this.textTargets = rule.text + ',' + rule.author;
    this.io = new IntersectionObserver(entries => {
      if (this.stopped || !session.active()) return;
      for (const entry of entries) {
        const el = entry.target;
        if (!this.roots.has(el)) continue;
        const b = entry.boundingClientRect, r = entry.rootBounds;
        if (entry.isIntersecting && r && (b.width > r.width || b.height > r.height)) this.oversized.add(el);
        else this.oversized.delete(el);
        if (el.isConnected && el.matches(this.observedCard) && inView(entry)) {
          this.eligible.add(el);
          if (!this.covered.has(el)) this.start(el);
        } else {
          this.eligible.delete(el);
          this.covered.delete(el);
          this.finish(el);
        }
      }
    }, { threshold: [0, .05, .1, .15, .2, .25, .3, .4, .5, .6, .75, 1] });
    this.mutation = new MutationObserver(records => this.update(records));
    this.mutation.observe(document.body, {
      childList: true, subtree: true, attributes: true, characterData: true,
      attributeFilter: ['href', 'permalink', 'data-testid', 'aria-hidden', 'hidden', 'data-private', 'data-sensitive',
        ...(rule.card.includes('.') ? ['class'] : []), ...(rule.detailIdAttribute ? [rule.detailIdAttribute] : [])],
    });
    document.addEventListener('scrollend', this.remeasure, true);
    this.observe(document.body);
  }

  // Very tall/wide cards can move from a sliver to half a viewport without
  // crossing an area-ratio threshold. Ask IO for fresh clipped geometry once.
  private remeasure = () => {
    if (this.stopped || !this.oversized.size || !this.session.active()) return;
    for (const el of this.oversized) {
      this.io.unobserve(el);
      this.io.observe(el);
    }
  };

  // Keep a fixed observer budget even when a waterfall never unmounts
  // old rows. Sparse hit tests run only on overflow, never on an idle clock.
  private replenish = () => {
    if (this.overflowTimer !== undefined) return;
    this.overflowTimer = window.setTimeout(() => {
      this.overflowTimer = undefined;
      if (this.stopped || !this.session.active() || !document.elementFromPoint) return;
      for (const x of [0.1, 0.3, 0.5, 0.7, 0.9]) {
        for (const y of [0.12, 0.38, 0.62, 0.88]) {
          const el = document.elementFromPoint(x * innerWidth, y * innerHeight)?.closest(this.observedCard);
          if (!el || this.roots.has(el)) continue;
          if (this.roots.size >= MAX_CARDS) {
            for (const old of this.roots) {
              if (this.eligible.has(old)) continue;
              this.forget(old);
              break;
            }
          }
          this.watch(el);
        }
      }
    }, 200);
  };

  private overflowed() {
    if (!this.overflow) {
      this.overflow = true;
      document.addEventListener('scroll', this.replenish, { passive: true, capture: true });
    }
    this.replenish();
  }

  private forget(el: Element) {
    this.roots.delete(el);
    this.eligible.delete(el);
    this.covered.delete(el);
    this.oversized.delete(el);
    this.io.unobserve(el);
    this.finish(el);
  }

  private watch(el: Element) {
    if (this.roots.has(el) || this.roots.size >= MAX_CARDS || el.parentElement?.closest(this.rule.card)) return;
    this.roots.add(el);
    this.io.observe(el);
  }

  private observe(root: Element) {
    if (this.roots.size >= MAX_CARDS) return this.overflowed();
    if (root.matches(this.observedCard)) this.watch(root);
    if (!root.firstElementChild || root.matches(this.rule.card)) return;
    for (const el of root.querySelectorAll(this.observedCard)) {
      if (this.roots.size >= MAX_CARDS) return this.overflowed();
      this.watch(el);
    }
  }

  private update(records: MutationRecord[]) {
    if (this.stopped || !this.session.active()) return;
    const changed = new Set<Element>();
    const added = new Set<Element>();
    let removed = records.length > 128;
    let detailChanged = false;
    for (let i = 0; i < Math.min(records.length, 128); i++) {
      const rec = records[i];
      const node = rec.type === 'characterData' ? rec.target.parentElement : rec.target;
      if (!(node instanceof Element)) continue;
      // Counter animations can change both classes and text every frame.
      // Class-only changes on unrelated leaves cannot expose a child card.
      if (rec.attributeName === 'class' && !node.firstElementChild && !this.roots.has(node) &&
          !node.matches(this.observedCard) && !node.matches('a[href]') && !node.closest(this.textTargets)) continue;
      if (rec.type === 'characterData' && !node.closest(this.textTargets)) continue;
      if (rec.type === 'childList' && rec.removedNodes.length <= 1 && rec.addedNodes.length <= 1
          && !(rec.addedNodes[0] instanceof Element) && !(rec.removedNodes[0] instanceof Element)
          && !node.closest(this.textTargets)) continue; // Counters and animation labels.
      if (this.roots.has(node) && !node.matches(this.observedCard)) this.forget(node);
      const card = node.closest(this.observedCard);
      if (this.observedCard === this.rule.detailCard && (!card || card === node) &&
          (rec.attributeName === this.rule.detailIdAttribute || rec.attributeName === 'hidden' ||
            rec.attributeName === 'aria-hidden' || rec.attributeName === 'class')) detailChanged = true;
      if (card) {
        if (this.eligible.has(card)) changed.add(card);
        else if (card === node && rec.type === 'attributes') this.watch(card);
      } else if (rec.type === 'attributes' && rec.attributeName !== 'href') {
        for (const el of this.eligibleCards()) if (node.contains(el)) changed.add(el);
      }
      // A card cannot own another tracked card. Ignore churn inside an
      // already tracked root for discovery, but still revalidate its identity.
      if (card && this.roots.has(card)) continue;
      if (rec.removedNodes.length) removed = true;
      for (const el of rec.addedNodes) {
        if (added.size >= 48) { this.overflowed(); break; }
        if (el instanceof Element && el.isConnected) added.add(el);
      }
    }
    if (records.length > 128) {
      this.overflowed();
      for (const el of this.eligibleCards()) changed.add(el);
    }
    if (removed) for (const el of this.roots) if (!el.isConnected) this.forget(el);
    for (const el of added) this.observe(el);
    // A stale detail can disappear or acquire its ID after the initial IO event.
    if (this.observedCard === this.rule.detailCard && (removed || added.size || detailChanged)) {
      for (const el of this.eligible) changed.add(el);
    }
    for (const el of changed) {
      if (!el.isConnected) continue;
      const old = this.visible.get(el);
      const candidate = this.candidates.get(el);
      const url = permalink(el, this.rule);
      const current = url && canonicalizeUrl(url.origin + url.pathname);
      if ((old || candidate) && (current !== (old?.item.url ?? candidate?.url) || feedOwner(el, this.rule) !== el)) {
        this.finish(el);
        this.eligible.delete(el);
        this.io.unobserve(el);
        this.io.observe(el);
        continue;
      }
      if (!old && !candidate && this.eligible.has(el) && !this.covered.has(el)) this.start(el);
      // Coalesce rendered text hydration. Mutation bursts should not force
      // style resolution or re-extract the card every time a counter changes.
      if (old) {
        old.dirty = true;
        // A detail or an empty placeholder may disappear before the 3s
        // checkpoint. Read once after a burst, while the route is still active.
        if ((!old.item.text || this.observedCard === this.rule.detailCard) && this.hydrationTimer === undefined) {
          this.hydrationTimer = window.setTimeout(() => {
            this.hydrationTimer = undefined;
            if (this.stopped || !this.session.active()) return;
            for (const [node, view] of this.visible) {
              if (view.dirty && exposed(node)) this.refresh(node, view);
            }
          }, 150);
        }
      }
    }
  }

  private *eligibleCards() {
    yield* this.visible.keys();
    yield* this.candidates.keys();
  }

  private start(el: Element) {
    if (this.visible.has(el) || this.candidates.has(el) ||
        this.visible.size + this.candidates.size >= MAX_VISIBLE) return;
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
    if (!exposed(el)) {
      this.covered.add(el);
      return;
    }
    const item = readItem(el, this.rule);
    if (!item || item.url !== pending.url) return;
    const { start } = pending;
    const view = { item, start, observedAt: Date.now(), seq: this.session.seq(), last: -1, engaged: false };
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
      privacy: observationPrivacy(),
      provenance: { connector: 'browser-mv3', locator: norm, source_id: parent + suffix },
    };
  }

  private publish(v: Exposure, now: number) {
    if (now < v.start || now <= v.last || (now - v.start < DWELL_MS && !v.engaged)) return;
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

  private refresh(el: Element, view: Exposure) {
    if (!view.dirty || this.stopped || !el.isConnected || !this.session.active()) return;
    view.dirty = false;
    const next = readItem(el, this.rule);
    if (next?.url !== view.item.url || !next.text ||
        (next.text === view.item.text && next.author === view.item.author)) return;
    view.item = next;
    view.observedAt = Date.now();
  }

  private finish(el: Element, now = Date.now()) {
    const pending = this.candidates.get(el);
    if (pending) {
      window.clearTimeout(pending.timer);
      this.candidates.delete(el);
    }
    const v = this.visible.get(el);
    if (v) {
      if (v.engaged || now - v.start >= DWELL_MS) this.refresh(el, v);
      this.publish(v, now);
    }
    this.visible.delete(el);
  }

  checkpoint(at: number) {
    if (this.stopped || !this.session.active()) return;
    for (const el of this.covered) {
      if (el.isConnected && exposed(el)) {
        this.covered.delete(el);
        this.start(el);
      }
    }
    for (const [el, view] of this.visible) {
      if (!exposed(el)) {
        this.covered.add(el);
        view.dirty = false;
        this.finish(el, at);
        continue;
      }
      this.refresh(el, view);
      if (view.last < 0 ? at - view.start >= 1500 : view.observedAt > view.last || at - view.last >= 60_000) {
        this.publish(view, at);
      }
    }
  }

  iconWrapper(target: Element): Element | null {
    if (!this.rule.icons || !target.closest('svg')) return null;
    for (const [selector] of Object.values(this.rule.icons)) {
      const wrapper = target.closest(selector);
      if (wrapper) return wrapper;
    }
    return null;
  }

  // Freeze the clicked identity before a virtualized card or button changes.
  // An edge click supplies object evidence, not a measured visibility interval.
  intent(target: Element, trusted: boolean): { ref: string; seq?: number } | undefined {
    if (!trusted || this.stopped || !this.session.active() || isExcludedInteractionNode(target)) return;
    const el = feedOwner(target, this.rule);
    if (!el) return;
    const control = feedControl(target, el, this.rule);
    const view = this.materialize(el);
    if (view) this.refresh(el, view);
    const item = view?.item ?? readItem(el, this.rule);
    if (!item) return;
    const current = permalink(el, this.rule);
    if (!current || canonicalizeUrl(current.origin + current.pathname) !== item.url) return;
    if (view) view.engaged = true;
    if (!control) return { ref: item.ref, seq: view?.seq };

    const now = Date.now();
    const key = item.ref + ':' + control.name;
    this.resolve(key, true);
    if (this.pending.size >= 8) this.resolve(this.pending.keys().next().value!, false, true);
    let snapshot = view ?? this.edge.get(el);
    if (!snapshot || (!view && (snapshot.item.url !== item.url || now - snapshot.start > 1250))) {
      snapshot = { item, start: now, observedAt: now, seq: this.session.seq(), last: -1, engaged: true };
      this.edge.set(el, snapshot);
    }
    if (snapshot.last < 0 || snapshot.observedAt > snapshot.last) this.publish(snapshot, now);
    const watcher = new MutationObserver(() => this.transition(key));
    const pending = { control, item, el, viewSeq: snapshot.seq, at: now, watcher,
      timer: window.setTimeout(() => this.resolve(key, false), 5000) };
    this.pending.set(key, pending);
    const options = { childList: true, subtree: true, attributes: true, characterData: true,
      attributeFilter: ['href', 'xlink:href', 'permalink', 'data-testid', 'aria-hidden', 'hidden',
        'aria-pressed', 'aria-checked', 'aria-label', 'title', 'data-state', 'disabled', 'aria-disabled', 'class'] };
    watcher.observe(el, options);
    // attributeFilter suppresses namespaced SVG attributes in Chromium.
    // Watch the control or its direct parent, never above the clicked card.
    if (this.rule.icons?.[control.name] || !el.contains(control.root)) {
      watcher.observe(control.watch ?? control.root, { childList: true, subtree: true, attributes: true, characterData: true });
    }
    return { ref: item.ref, seq: snapshot.seq };
  }

  private state(p: Pending) {
    if (!this.session.active() || !p.el.isConnected) return null;
    const url = permalink(p.el, this.rule);
    if (!url || canonicalizeUrl(url.origin + url.pathname) !== p.item.url) return null;
    const active = p.control.read();
    return active === null ? null : active === (p.control.action === p.control.name);
  }

  private transition(key: string) {
    const p = this.pending.get(key);
    if (!p) return;
    const changed = this.state(p);
    if (changed === null) {
      // A missing/replaced control cannot contribute stable time. An in-place
      // permalink swap permanently breaks the link to the clicked object.
      const url = p.el.isConnected && permalink(p.el, this.rule);
      if (!url || canonicalizeUrl(url.origin + url.pathname) !== p.item.url) this.resolve(key, false, true);
      else if (p.observed != null) {
        p.observed = undefined;
        window.clearTimeout(p.timer);
        p.timer = window.setTimeout(() => this.resolve(key, false), Math.max(0, p.at + 5000 - Date.now()));
      }
    } else if (!changed && p.observed != null) {
      this.resolve(key, false);
    } else if (changed && p.observed == null) {
      p.observed = Date.now();
      window.clearTimeout(p.timer);
      p.timer = window.setTimeout(() => this.resolve(key, false), 650);
    }
  }

  private resolve(key: string, nextClick: boolean, interrupted = false) {
    const p = this.pending.get(key);
    if (!p) return;
    this.pending.delete(key);
    p.watcher.disconnect();
    window.clearTimeout(p.timer);
    const now = Date.now();
    const state = interrupted ? null : this.state(p);
    const observed = p.observed;
    const stable = state === true && observed != null && (nextClick || now - observed >= 600);
    const event = this.event(p.item, p.at, Math.min(p.at + 5000, stable ? observed : now),
      '#reaction-' + this.session.seq(), 'feed_reaction');
    event.context.view_seq = p.viewSeq;
    event.context.reaction = p.control.action;
    event.context.reaction_evidence = stable ? 'ui_transition' :
      state === false && observed != null ? 'rolled_back' : 'unconfirmed';
    this.session.emit(event);
  }

  close(now = Date.now(), discard = false) {
    this.stopped = true;
    this.io.disconnect();
    this.mutation.disconnect();
    window.clearTimeout(this.overflowTimer);
    window.clearTimeout(this.hydrationTimer);
    document.removeEventListener('scrollend', this.remeasure, true);
    if (this.overflow) document.removeEventListener('scroll', this.replenish, true);
    for (const [key, p] of this.pending) {
      if (!discard) this.resolve(key, false, true);
      else { p.watcher.disconnect(); window.clearTimeout(p.timer); }
    }
    this.pending.clear();
    for (const { timer } of this.candidates.values()) window.clearTimeout(timer);
    this.candidates.clear();
    if (!discard) for (const el of this.visible.keys()) this.finish(el, now);
    this.visible.clear();
    this.eligible.clear();
    this.oversized.clear();
    this.covered.clear();
    this.roots.clear();
  }
}
