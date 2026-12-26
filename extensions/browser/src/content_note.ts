import { observationPrivacy } from './observation_privacy';
import { isExcludedContentNode, isExcludedInteractionNode, isExcludedSelection } from './extractor';
import { feedItemUrl, isFeedSelection, readItem } from './feed';
import { feedOwner } from './feed_controls';
import { feedAllowed, feedSite, type FeedRecipe } from './feed_recipe';
import { captureContext } from './page_evidence';
import { readingLength } from './reading';
import { canonicalizeUrl, containsInlineSecret, redactInlineSecrets } from './sanitizer';
import type { BrowserRawEvent } from './types';

const PRIVATE = 'input,textarea,select,form,[contenteditable],[role=textbox],[data-private],[data-sensitive],' +
  '[role=log],.private,.chat,.messages,.inbox,.conversation';
const LIMIT = 4096;

export interface NoteAnchor {
  target: WeakRef<Element>;
  visit: string;
  opened: number;
  hadSelection: boolean;
  item?: string;
}

// Remember only an element and its identity. No selected text, page extraction,
// storage, or background messages when the user simply opens the native menu.
export function noteAnchor(target: Element, visit: string, rule = feedSite(location.href)): NoteAnchor | undefined {
  if (target.closest(PRIVATE)) return;
  // Some browsers automatically select a single word *after* dispatching
  // contextmenu. Only an existing selection represents the owner's choice.
  const selection = window.getSelection();
  if (selection && selection.rangeCount > 1) return;
  const hadSelection = !!selection && !selection.isCollapsed && selection.rangeCount === 1
    && selection.getRangeAt(0).intersectsNode(target);
  const anchor: NoteAnchor = { target: new WeakRef(target), visit, opened: Date.now(), hadSelection };
  if (!rule) return anchor;
  const card = feedOwner(target, rule);
  const item = card && feedItemUrl(card, rule);
  return item ? { ...anchor, item } : undefined;
}

function pageText(target: Element) {
  // A bounded sample of one article, never the text of the whole window.
  let root = target.closest('article,[role=article],[itemprop=articleBody]');
  if (!root) {
    const articles = document.querySelectorAll('article,[role=article],[itemprop=articleBody]');
    root = articles.length === 1 ? articles[0] : target.closest('p,blockquote,pre,figcaption');
  }
  if (!root || isExcludedContentNode(root) || root.closest(PRIVATE)) return { text: '', truncated: false };
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  let text = '', count = 0;
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (++count > 256 || text.length > LIMIT) break;
    const el = node.parentElement;
    if (!el || el.closest(PRIVATE + ',[role=comment],.comment-item,nav,aside,footer,[role=button]') ||
        isExcludedContentNode(node)) continue;
    const snippet = (node as Text).substringData(0, LIMIT + 256 - text.length).replace(/\s+/g, ' ').trim();
    if (snippet) text += (text ? ' ' : '') + snippet;
  }
  return { text, truncated: count > 256 || text.length > LIMIT };
}

export function buildContentNote(anchor: NoteAnchor | undefined, params: {
  visit: string; seq: number; dwell: number; depth: number; selectionText?: string;
}, rule: FeedRecipe | undefined = feedSite(location.href)): BrowserRawEvent | undefined {
  const now = Date.now();
  const target = anchor?.target.deref();
  if (!anchor || !target?.isConnected || anchor.visit !== params.visit ||
      now < anchor.opened || now - anchor.opened > 60_000 || target.closest(PRIVATE) ||
      isExcludedInteractionNode(target) || document.visibilityState !== 'visible') return;
  const href = location.href;
  const url = canonicalizeUrl(href).split('?')[0];
  if (url.length > 8192 || containsInlineSecret(url)) return;
  const card = rule && feedOwner(target, rule);
  const item = card && rule && readItem(card, rule);
  if (rule && (!feedAllowed(href, rule) || !item || item.url !== anchor.item)) return;
  if (!rule && anchor.item) return;

  const selection = window.getSelection();
  const selected = anchor.hadSelection ? params.selectionText?.trim() : undefined;
  let text = '', truncated = false;
  if (selected) {
    if (!selection || selection.rangeCount !== 1 || selection.isCollapsed ||
        !selection.getRangeAt(0).intersectsNode(target) || isExcludedSelection(selection) ||
        (rule && (!isFeedSelection(selection, rule) || !card?.contains(selection.anchorNode))) ||
        selected !== selection.toString().trim()) return;
    const range = selection.getRangeAt(0);
    const node = range.commonAncestorContainer;
    const scope = node instanceof Element ? node : node.parentElement;
    if (!scope || scope.closest(PRIVATE) ||
        Array.from(scope.querySelectorAll(PRIVATE)).some(n => range.intersectsNode(n))) return;
    text = selected;
  } else {
    // A stale menu must never silently widen a selection to its whole page.
    if (anchor.hadSelection) return;
    ({ text, truncated } = item || pageText(target));
  }
  const clean = redactInlineSecrets(text);
  text = clean.slice(0, LIMIT).replace(/[\uD800-\uDBFF]$/, '');
  const title = item ? '' : redactInlineSecrets(document.title).slice(0, 512).replace(/[\uD800-\uDBFF]$/, '');
  const size = readingLength(text);
  const parent = 'mv3:' + params.visit;
  return {
    source: 'browser', kind: 'content_note', actor: 'self', t_start: now, t_end: now,
    content: { url, url_norm: url, title, text, ...(item ? { author: item.author } : {}) },
    context: {
      ...captureContext(href, params.visit, params.seq), parent_source_id: parent,
      action: 'note', action_source: 'extension_command', curation_tier: 'raw',
      note_target: selected ? 'selection' : item ? 'post' : 'page',
      ...(item ? { item_url: item.url, item_ref: item.ref } : {}),
      content_source: selected ? 'selection' : text ? 'dom' : 'metadata',
      content_observed_at_ms: now, word_count: size.han_chars + size.latin_words,
      truncated: truncated || clean.length > text.length, dwell_ms: Math.round(params.dwell), scroll_depth: params.depth,
    },
    privacy: observationPrivacy(),
    provenance: { connector: 'browser-mv3', locator: url, source_id: parent + '#note-' + params.seq },
  };
}
