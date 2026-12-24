import { isExcludedInteractionNode } from './extractor';
import type { FeedAction, FeedRecipe } from './feed_recipe';
import { classifyControl } from './object_semantics';
import type { Reaction } from './types';

const inverse = { like: 'unlike', save: 'unsave', repost: 'unrepost', upvote: 'unupvote' } as const;
const privateSurface = [
  'form', 'dialog', '[role=dialog]', '[role=alertdialog]', '[role=log]', '[aria-modal=true]',
  '[contenteditable]', '[role=textbox]', '[data-private]', '[data-sensitive]', '[inert]',
  '[role=comment]', '[data-comment-id]', '.comment', '.comment-item', 'blockquote', 'q',
  '.chat', '.messages', '.inbox', '.conversation', '[aria-hidden=true]', '[hidden]',
].join(',');

// Follow only the clicked control's own open shadow hosts. Never enumerate
// arbitrary shadow trees, form controls, or unrelated menus.
export function feedOwner(target: Element, rule: FeedRecipe): Element | null {
  let el = target;
  for (let depth = 0; depth < 5; depth++) {
    if (!el.isConnected || el.closest(privateSurface)) return null;
    const card = el.closest(rule.card);
    const root = el.getRootNode();
    if (root === document) return card && !card.parentElement?.closest(rule.card) && card.closest(rule.root) ? card : null;
    if (card || !(root instanceof ShadowRoot) || root.mode !== 'open') return null;
    el = root.host;
  }
  return null;
}

// Inspect only the fragment. Never fetch a sprite or retain its URL.
function symbolId(icon: Element): string | null {
  const ref = icon.getAttribute('href') ?? icon.getAttribute('xlink:href');
  if (!ref || ref.length > 2048) return null;
  if (ref.startsWith('#')) return ref.slice(1);
  if (/[?@\\\s\x00-\x1f]/.test(ref)) return null;
  try {
    const url = new URL(ref, icon.baseURI);
    if (url.protocol !== 'https:' || url.origin !== location.origin || url.username || url.password ||
        url.search || !url.pathname.endsWith('.svg')) return null;
    return url.hash.slice(1);
  } catch {
    return null;
  }
}

export interface FeedControl {
  name: FeedAction;
  action: Reaction;
  root: Element;
  // true = positive state observed, false = negative, null = ambiguous
  read: () => boolean | null;
}

export function feedControl(target: Element, card: Element, rule: FeedRecipe): FeedControl | undefined {
  const available = (el: Element) => feedOwner(el, rule) === card &&
    !el.matches(':disabled,[aria-disabled=true],[type=submit],[form]') && !isExcludedInteractionNode(el);
  for (const [key, pair] of Object.entries(rule.controls)) {
    const name = key as FeedAction;
    const clicked = pair.map(sel => target.closest(sel));
    const root = clicked[0] ?? clicked[1];
    if (!root || !available(root) || (clicked[0] && clicked[1])) continue;
    const read = () => {
      const controls = card.querySelectorAll(pair.join(','));
      if (controls.length > 16) return null;
      const found = [...controls].filter(available);
      if (found.length !== 1 || found[0].matches(pair[0]) === found[0].matches(pair[1])) return null;
      return found[0].matches(pair[1]);
    };
    if (read() !== !!clicked[1]) return;
    return { name, root, action: clicked[1] ? inverse[name] : name, read };
  }
  for (const [key, [wrapper, off, on]] of Object.entries(rule.icons ?? {})) {
    const root = target.closest(wrapper);
    if (!root || !available(root)) continue;
    const name = key as FeedAction;
    const read = () => {
      if (!available(root)) return null;
      const icons = root.querySelectorAll('svg use');
      if (icons.length !== 1) return null;
      const id = symbolId(icons[0]);
      if (!id) return null;
      const inactive = Array.isArray(off) ? off.includes(id) : off === id;
      const active = Array.isArray(on) ? on.includes(id) : on === id;
      return active === inactive ? null : active;
    };
    const state = read();
    if (state != null) return { name, root, action: state ? inverse[name] : name, read };
  }
  if (!rule.semantic?.length) return;
  const root = target.closest('button,[role=button],[role=switch],[role=checkbox],[role=menuitem]');
  if (!root || !available(root)) return;
  // Match only the clicked entry inside this card's own open shadow tree.
  // Opening a menu, a detached menu or a lost label cannot confirm a save.
  const entry = root.matches('[role=menuitem]');
  if (entry && (!(root.getRootNode() instanceof ShadowRoot) || !rule.semantic.includes('save'))) return;
  const label = classifyControl(root, true);
  const name = rule.semantic.find(key => label?.action === key || label?.action === inverse[key]);
  if (!name || !label || (entry && name !== 'save')) return;
  return { name, root, action: label.action, read: () => {
    const action = available(root) && classifyControl(root, true)?.action;
    return action === name ? false : action === inverse[name] ? true : null;
  } };
}
