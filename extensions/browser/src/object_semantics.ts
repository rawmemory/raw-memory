import { isExcludedInteractionNode } from './extractor';
import { eligibleObjectUrl } from './object_policy';
import { canonicalizeUrl, containsInlineSecret, redactInlineSecrets, stableShortHash } from './sanitizer';
import type { Reaction } from './types';

export interface SemanticObject {
  ref: string;
  type: 'post' | 'comment' | 'article' | 'product' | 'video' | 'audio';
  source: 'permalink' | 'identifier' | 'local';
  url?: string;
  title: string;
  text: string;
  author: string;
  published?: number;
  truncated: boolean;
}

const ID_ATTRIBUTES = ['data-comment-id', 'data-post-id', 'data-article-id', 'data-product-id', 'data-item-id'];
const SCHEMAS: Record<string, SemanticObject['type']> = {
  Comment: 'comment', Article: 'article', NewsArticle: 'article', BlogPosting: 'post',
  DiscussionForumPosting: 'post', SocialMediaPosting: 'post', Product: 'product',
  VideoObject: 'video', AudioObject: 'audio',
};
const COMMENT = '[role=comment],[itemprop~=comment],[data-comment-id],.comment,.comment-item';
export const OBJECT_SELECTOR = [
  'article', '[role=article]', COMMENT, 'video', 'audio', '[role=feed] > li', '[role=feed] > [role=listitem]',
  ...ID_ATTRIBUTES.map(name => '[' + name + ']'),
  ...Object.keys(SCHEMAS).map(type => '[itemtype$="/' + type + '"]'),
].join(',');
const FALLBACK = 'li,[role=listitem],section';
const PRIVATE = [
  'form', 'input', 'select', 'textarea', 'option', '[contenteditable]', '[role=textbox]', '[role=searchbox]',
  '[role=combobox]', '[role=spinbutton]', '[role=form]', '[role=log]', 'dialog', '[role=dialog]',
  '[role=alertdialog]', '[aria-modal=true]', '[hidden]', '[inert]', '[aria-hidden=true i]', 'details:not([open])',
  '[data-private]', '[data-sensitive]', '.private', '.chat', '.messages', '.inbox', '.conversation',
  '[class*="chat-"]', '[class*="message-list"]', '[class*="conversation-"]', '[role=alert]',
  '[aria-label*="private" i]', '[aria-label*="inbox" i]', '[aria-label*="messages" i]',
  '[aria-label*="chat" i]', '[aria-label*="私信"]', '[aria-label*="聊天"]', '[aria-label*="消息"]',
  'nav', '[role=navigation]', '[role=menu]', '[role=menubar]',
].join(',');

export function privateContext(el: Element): boolean {
  return !el.isConnected || el.getRootNode() !== el.ownerDocument || !!el.closest(PRIVATE)
    || isExcludedInteractionNode(el);
}

function objectType(el: Element): SemanticObject['type'] {
  if (el.matches(COMMENT)) return 'comment';
  if (el.localName === 'video' || el.localName === 'audio') return el.localName;
  const schema = el.getAttribute('itemtype')?.split('/').at(-1);
  if (schema && Object.hasOwn(SCHEMAS, schema)) return SCHEMAS[schema];
  if (el.hasAttribute('data-product-id')) return 'product';
  if (el.hasAttribute('data-article-id')) return 'article';
  if (el.hasAttribute('data-post-id') || el.closest('[role=feed]')) return 'post';
  return el.localName === 'article' ? 'article' : 'post';
}

// Only expose a permalink whose PATH identifies the object. Never collapse
// several query- or fragment-addressed comments onto the same parent URL.
function permalink(href: string, doc: Document): string | undefined {
  if (!href || href.length > 2048 || /^[#?]/.test(href.trim())) return;
  try {
    const url = new URL(href, doc.baseURI);
    if (url.origin !== doc.location.origin || url.username || url.password || url.hash ||
        url.pathname === '/' || /^(?:\/(?:users?|profiles?|authors?)\/[^/]+|\/@[^/]+)\/?$/i.test(url.pathname)) return;
    if (canonicalizeUrl(url.href).includes('?')) return;
    const clean = canonicalizeUrl(url.origin + url.pathname);
    if (clean.length <= 2048 && !clean.includes('[REDACTED]') && !containsInlineSecret(clean)
        && eligibleObjectUrl(clean)) return clean;
  } catch { /* Invalid URL: keep the object local. */ }
}

const CONTROL = 'button,[role=button],[role=switch],[role=checkbox]';
const OMIT = [
  PRIVATE, CONTROL, OBJECT_SELECTOR, 'script', 'style', 'noscript', 'template', 'iframe', 'object', 'embed',
  'canvas', 'svg', 'math', 'blockquote', 'q', 'footer', '[role=toolbar]', '[role=tooltip]',
  '[role=menuitem]', '[role=status]', 'output', 'meter', 'progress',
].join(',');
const HEADING = 'h1,h2,h3,h4,h5,h6,[role=heading],[itemprop~=headline]';
const AUTHOR = '[rel~=author],[itemprop~=author],[itemprop~=creator],.author,.byline';
const MAX_TITLE = 160;
const MAX_TEXT = 512;
const MAX_AUTHOR = 96;
const MAX_NODES = 128;
const MAX_DEPTH = 15;
const localKeys = new WeakMap<Element, string>();

function hidden(el: Element): boolean {
  const css = el.ownerDocument.defaultView?.getComputedStyle(el);
  return !css || css.display === 'none' || css.visibility === 'hidden' || css.visibility === 'collapse'
    || css.opacity === '0' || css.contentVisibility === 'hidden';
}

function cleanText(text: string, cap: number) {
  const safe = redactInlineSecrets(text).replace(/\b(?:cookie|set-cookie|token|secret|session[_-]?id)\s*[:=].*$/i,
    '[REDACTED_SECRET]');
  return safe.replace(/\s+/g, ' ').trim().slice(0, cap).replace(/[\uD800-\uDBFF]$/, '');
}

function localRef(el: Element, fingerprint: string) {
  let key = localKeys.get(el);
  if (!key) {
    key = crypto.randomUUID();
    localKeys.set(el, key);
  }
  return stableShortHash(key + ':' + fingerprint);
}

/** Inspect a bounded subtree. A descendant object owns its links, author and
 * text. Neither label toggles nor counters inside controls change identity. */
function inspect(el: Element, identityOnly: boolean): SemanticObject | null {
  const explicit = el.matches(OBJECT_SELECTOR);
  if ((!explicit && !el.matches(FALLBACK)) || privateContext(el)) return null;
  if (el.querySelector('input[type=password i],input[autocomplete^="cc-" i],input[autocomplete="one-time-code" i]')) {
    return null;
  }
  const type = objectType(el);
  const doc = el.ownerDocument;
  const media = el.localName === 'video' || el.localName === 'audio';
  let title = '', text = '', author = '', links = '', count = 0, truncated = false;
  let titleRoot: Element | undefined;
  let published: number | undefined;
  let rank = 0, url: string | undefined;
  // Defer CSS and text reads. Revalidating a stable identity only needs the
  // visibility of its links, not the style of every descendant of a long post.
  const fragments: [Text, boolean, Element | undefined][] = [];
  const rendered = new Map<Element, boolean>();
  function visible(node: Element): boolean {
    if (node === el) return true;
    const seen = rendered.get(node);
    if (seen != null) return seen;
    const result = !!node.parentElement && visible(node.parentElement) && !hidden(node);
    rendered.set(node, result);
    return result;
  }
  function offer(href: string, priority: number) {
    if (priority < rank) return;
    const candidate = permalink(href, doc);
    if (priority > rank) url = candidate;
    else if (url !== candidate) url = undefined;
    rank = priority;
  }

  function visit(parent: Element, depth: number, by: boolean, heading?: Element, anchor?: string) {
    for (let n = parent.firstChild; n; n = n.nextSibling) {
      if (++count > MAX_NODES || depth > MAX_DEPTH) { truncated = true; return; }
      if (n.nodeType === Node.TEXT_NODE) {
        fragments.push([n as Text, by, heading]);
        continue;
      }
      if (n.nodeType !== Node.ELEMENT_NODE) continue;
      const child = n as Element;
      if (child.matches(OMIT) || child.shadowRoot || (!explicit && child.matches(FALLBACK))) continue;
      const isBy = by || child.matches(AUTHOR);
      const isHeading = heading ?? (child.matches(HEADING) ? child : undefined);
      if (!identityOnly && child.localName === 'time' && !published && !isBy &&
          child.matches('[itemprop~=datePublished],[pubdate]') && visible(child)) {
        // Other dates may describe an upcoming event or a subsequent edit.
        // Do not infer an instant from a calendar day or a missing time zone.
        const stamp = child.getAttribute('datetime') || '';
        if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d\d:\d\d)$/i.test(stamp)) {
          const at = Date.parse(stamp);
          if (at > 0 && at <= Date.now()) published = at;
        }
      }
      const href = child.matches('a[href]') ? child.getAttribute('href')! : anchor;
      if (!isBy && href && visible(child)) {
        if (child.localName === 'a') links += href.slice(0, 256) + '\n';
        if (child.matches('[rel~=bookmark],[itemprop~=url],[itemprop~=mainEntityOfPage]')) offer(href, 3);
        else if (child.localName === 'time') offer(href, 2);
        else if (isHeading && (!heading || child.localName === 'a')) offer(href, 1);
      }
      if (child.localName !== 'time' && child.firstChild) visit(child, depth + 1, isBy, isHeading, href);
      if (count >= MAX_NODES && n.nextSibling) { truncated = true; return; }
    }
  }

  if (media) {
    const player = el as HTMLMediaElement;
    text = (el.getAttribute('aria-label') || el.getAttribute('title') || '').slice(0, 768);
    if (/\b(?:https?:\/\/|blob:|data:)|\.(?:m3u8|mpd|mp4|m4a|mp3|ogg|wav|webm|mov|flac)(?:$|[?#])/i.test(text)) text = '';
    title = text;
    // A stream URL can contain credentials. It is never a permalink or a label.
    links = (player.currentSrc || player.getAttribute('src') || '').slice(0, 2048);
  } else if (!el.shadowRoot) {
    visit(el, 1, false);
  }
  const itemId = el.getAttribute('itemid');
  if (itemId && /^(?:https?:|\/)/i.test(itemId)) offer(itemId, 4);
  const attr = ID_ATTRIBUTES.find(name => el.hasAttribute(name));
  const id = attr ? el.getAttribute(attr) : itemId;
  const identifier = id && /^[a-z\d_.:-]{1,128}$/i.test(id) && !containsInlineSecret(id) ? id : undefined;
  if (!explicit && !url && !identifier) return null;
  if (!identityOnly || (!url && !identifier)) {
    for (const [node, by, heading] of fragments) {
      // Keep lookahead for redaction before truncating. Never read a subtree's textContent.
      const bodyLeft = (by ? MAX_AUTHOR - author.length : MAX_TEXT - text.length) + 256;
      const canTitle = !identityOnly && heading && !by && (!titleRoot || titleRoot === heading);
      const left = Math.max(bodyLeft, canTitle ? MAX_TITLE - title.length + 256 : 0);
      if (left <= 0 || !node.parentElement || !visible(node.parentElement)) continue;
      const raw = node.substringData(0, left);
      if (node.length > bodyLeft) truncated = true;
      if (canTitle) {
        const part = raw.slice(0, Math.max(0, MAX_TITLE - title.length + 256)).replace(/\s+/g, ' ').trim();
        if (part) {
          titleRoot = heading;
          title += (title ? ' ' : '') + part;
        }
      }
      if (bodyLeft <= 0) continue;
      const fragment = raw.slice(0, bodyLeft).replace(/\s+/g, ' ').trim();
      if (fragment && by) author += (author ? ' ' : '') + fragment;
      else if (fragment) text += (text ? ' ' : '') + fragment;
    }
  }
  if (!media && !text && !url && !identifier) return null;

  const ref = url ? stableShortHash(url)
    : identifier ? stableShortHash([doc.location.origin, type, identifier].join('|'))
    : localRef(el, [type, author, text, links].join('|'));
  return {
    ref, type, source: url ? 'permalink' : identifier ? 'identifier' : 'local', ...(url ? { url } : {}),
    title: identityOnly ? '' : cleanText(title, MAX_TITLE),
    ...(published ? { published } : {}),
    text: identityOnly ? '' : cleanText(text, MAX_TEXT),
    author: identityOnly ? '' : cleanText(author, MAX_AUTHOR),
    truncated: truncated || title.length > MAX_TITLE || text.length > MAX_TEXT || author.length > MAX_AUTHOR,
  };
}

export function objectIdentity(el: Element): string | null {
  return inspect(el, true)?.ref ?? null;
}

export function resolveObject(el: Element): SemanticObject | null {
  return inspect(el, false);
}

/** Plain list rows and sections are considered only along a clicked control's
 * path. Do not register every list item on every page for visibility tracking. */
export function objectRoot(target: Element): Element | null {
  if (privateContext(target)) return null;
  let depth = 0, fallbacks = 0;
  for (let el: Element | null = target; el; el = el.parentElement) {
    if (++depth > 32) break;
    if (el.matches(OBJECT_SELECTOR)) return el;
    if (el.matches(FALLBACK)) {
      if (++fallbacks > 3) break;
      if (objectIdentity(el)) return el;
    }
  }
  return null;
}

const ACTIONS: [Reaction, Reaction, RegExp, RegExp][] = [
  ['like', 'unlike', /^(like|点赞|赞|喜欢)$/, /^(unlike|liked|remove like|取消点赞|取消赞|取消喜欢|已点赞|已赞|已喜欢)$/],
  ['save', 'unsave', /^(save|bookmark|add bookmark|收藏|保存|加入收藏)$/,
    /^(unsave|saved|unbookmark|bookmarked|remove bookmark|remove from (?:saved|bookmarks)|取消收藏|取消保存|已收藏|已保存)$/],
  ['repost', 'unrepost', /^(repost|转发)$/, /^(unrepost|reposted|undo repost|取消转发|已转发)$/],
  ['upvote', 'unupvote', /^(upvote|up vote|赞同|顶)$/, /^(undo upvote|remove upvote|upvoted|取消赞同|已赞同|取消顶)$/],
  ['downvote', 'undownvote', /^(downvote|down vote|反对|踩)$/, /^(undo downvote|remove downvote|downvoted|取消反对|已反对|取消踩)$/],
  ['follow', 'unfollow', /^(follow|关注)$/, /^(unfollow|following|取消关注|已关注)$/],
];

// Consult only the control's accessible name, never a surrounding post or
// button value. The label itself is discarded even for recognized actions.
function shortLabel(root: Element, budget = 24): string {
  let count = 0, text = '';
  function collect(el: Element) {
    for (let n = el.firstChild; n; n = n.nextSibling) {
      if (++count > budget || text.length > 128) return;
      if (n.nodeType === Node.TEXT_NODE) text += ' ' + (n as Text).substringData(0, 129);
      if (n.nodeType !== Node.ELEMENT_NODE) continue;
      const child = n as Element;
      // SVG titles contribute to the accessible name even though the title
      // element itself is not visually rendered.
      const svgTitle = el.localName === 'svg' && child.localName === 'title';
      if (child.matches(PRIVATE + ',script,style,template') || (!svgTitle && hidden(child))) continue;
      if (child.localName === 'svg' && child.hasAttribute('aria-label')) text += ' ' + child.getAttribute('aria-label');
      else collect(child);
    }
  }
  collect(root);
  return count > budget || text.length > 128 ? '' : text.trim();
}

function controlName(control: Element, feedEntry: boolean): string {
  const by = control.getAttribute('aria-labelledby')?.trim();
  if (by) {
    if (by.length > 256) return '';
    const ids = by.split(/\s+/);
    if (ids.length > 3) return '';
    const labels = ids.map(id => control.ownerDocument.getElementById(id));
    if (labels.some(label => !label || privateContext(label))) return '';
    return labels.map(label => shortLabel(label!)).join(' ');
  }
  // Templated menu items can include many framework comment nodes around one word.
  return control.getAttribute('aria-label')?.trim() || control.getAttribute('title')?.trim()
    || shortLabel(control, feedEntry ? 64 : 24);
}

// The scoped feed observer validates the full path through open shadow
// hosts before opting in. Unscoped pages stay in the top document.
export function classifyControl(control: Element, scopedFeed = false): { action: Reaction; state: boolean | null } | null {
  const feedEntry = scopedFeed && control.matches('[role=menuitem]');
  if ((!feedEntry && !control.matches(CONTROL)) || (scopedFeed ? !!control.closest(PRIVATE) : privateContext(control)) ||
      control.matches('[disabled],[aria-disabled=true i],[type=submit i],[type=reset i],[form]')) return null;
  const label = controlName(control, feedEntry);
  if (!label || label.length > 128) return null;
  const name = label.toLowerCase().replace(/\s+/g, ' ')
    .replace(/^[\d,.]+[kmb万亿]?\s+(?:(?:likes?|votes?|bookmarks?|reposts?)[.,]?\s+)?/, '')
    .replace(/[\s,·]*\(?[\d,.]+[kmb万亿]?\)?$/, '')
    .replace(/ (?:this )?(?:post|article|comment|video)$/, '').trim();
  for (const [positive, negative, on, off] of ACTIONS) {
    const inverse = off.test(name);
    if (!inverse && !on.test(name)) continue;
    let state: boolean | null = inverse ? true : null;
    for (const attr of ['aria-pressed', 'aria-checked', 'data-state']) {
      const value = control.getAttribute(attr)?.toLowerCase();
      if (value == null) continue;
      const active = /^(?:true|on|checked|active|selected)$/.test(value);
      if (!active && !/^(?:false|off|unchecked|inactive|unselected)$/.test(value)) return null;
      if (state != null && state !== active) return null;
      state = active;
    }
    return { action: state ? negative : positive, state };
  }
  return null;
}
