/**
 * Resilient multi-tier page Markdown extractor (REC-246 / REC-287):
 *   0. Native Markdown First:
 *      - Direct `text/markdown` documents, raw `.md` `<pre>` views, or embedded raw Markdown sources
 *      - Same-origin `<link rel="alternate" type="text/markdown">` safe zero-cookie fetch (`extractPageArticleAsync`)
 *      - Single-document rendered Markdown views (`.markdown-body`, wiki/README/blob views) -> `dom_markdown`
 *   Structured documents: compare source examples and tables with Readability before GFM conversion.
 *   1. Primary: `defuddle` + full-fidelity GFM HTML-to-Markdown conversion (preserving H1-H6, tables, nested lists, tasks, code langs, links, images)
 *   2. Fallback: `@mozilla/readability` + full-fidelity GFM HTML-to-Markdown conversion
 *   3. Structured SPA & Shadow-DOM container extractor (live DOM, preserves open ShadowRoots & `<slot>`)
 *   4. Structured metadata fallback: JSON-LD `articleBody` / `text`
 *   5. Final fallback: cleaned visible DOM Markdown (`dom_markdown` — NEVER raw `document.body.textContent`
 *      which leaks `<script>` / `<style>` / `__NEXT_DATA__` payloads)
 */

import Defuddle from 'defuddle';
import { fromDom } from 'hast-util-from-dom';
import { toMdast } from 'hast-util-to-mdast';
import { toMarkdown } from 'mdast-util-to-markdown';
import { gfmToMarkdown } from 'mdast-util-gfm';
import { readingLength } from './reading';
import type { ArticleEstimate } from './types';
import { Readability } from '@mozilla/readability';
import {
  containsInlineSecret,
  isDomainBlocked,
  isSensitiveQueryParam,
  redactInlineSecrets,
  sanitizeArticleUrl,
} from './sanitizer';
import type { ContentFormat, ContentSource, ExtractorKind } from './types';

export type { ContentFormat, ExtractorKind };

export interface ExtractedArticle {
  title: string;
  markdown: string;
  summary: string;
  author?: string;
  site?: string;
  format: ContentFormat;
  extractor: ExtractorKind;
  wordCount: number;
  contentSource: Exclude<ContentSource, 'selection' | 'none'>;
  /** UTF-16 code units of the selected, cleaned extraction before the storage cap. */
  originalChars: number;
  truncated: boolean;
  markdownSourceUrl?: string;
}

const MAX_EXTRACTED_CHARS = 60_000;
const MAX_ALTERNATE_FETCH_CHARS = 250_000;
const DEFAULT_ALTERNATE_TIMEOUT_MS = 2_500;

const SKIP_TAGS = new Set([
  'script',
  'style',
  'noscript',
  'template',
  'svg',
  'iframe',
  'canvas',
  'audio',
  'video',
  'object',
  'embed',
  'form',
  'button',
  'input',
  'select',
  'textarea',
  'option',
  'dialog',
  'menu',
  'head',
  'meta',
  'link',
]);

const BOILERPLATE_TAGS = new Set(['nav', 'footer', 'aside']);
const OWN_EXTENSION_IDS = new Set([
  'context-hub-contextual-sidebar-host',
  'context-hub-clip-toast-host',
  'context-hub-note-feedback',
  'context-hub-promnesia-sidebar',
  'raw-memory-clip-toast',
]);

// Multi-node thread/conversation selectors
const MULTI_NODE_SELECTORS: readonly string[] = [
  '[data-testid="tweetText"]',
  '[data-message-author-role]',
  '[data-testid="user-message"], [data-testid="assistant-message"]',
  '.comment-body',
];

// Single-document rendered Markdown views (code-hosting README/blob/wiki & docs sites)
const RENDERED_MARKDOWN_SELECTORS: readonly string[] = [
  '#readme article.markdown-body',
  '#repo-content-turbo-frame article.markdown-body',
  '.blob-wrapper .markdown-body',
  '.wiki-content .markdown-body',
  '.file-holder .md',
  '[data-testid="markdown-body"]',
  'article.markdown-body',
  '.markdown-body',
];

// High-precision editorial/article containers (can supersede truncated Defuddle/Readability)
const SPECIFIC_ARTICLE_SELECTORS: readonly string[] = [
  '#js_content',
  '.rich_media_content',
  '.Post-RichText',
  '.RichContent-inner',
  '.markdown-body',
  '.notion-page-content',
  '.docx-editor-container',
  '[itemprop="articleBody"]',
  'shreddit-post [slot="text-body"]',
  '[data-test-id="post-content"]',
  '[data-testid="post-content"]',
  '.article-content',
  '.post-content',
  '.entry-content',
  'article',
];

// Broader layout fallbacks (used only if specific article selectors yielded nothing substantial)
const GENERIC_MAIN_SELECTORS: readonly string[] = [
  'shreddit-post',
  'main',
  '[role="main"]',
  '#main-content',
];

const UNSAFE_URL_SCHEMES = new Set(['javascript:', 'data:', 'vbscript:', 'file:', 'blob:', 'about:']);
const MARKDOWN_MEDIA_TYPES = new Set(['text/markdown', 'text/x-markdown']);
const DECORATIVE_ALT_WORDS = new Set([
  'icon',
  'logo',
  'spacer',
  'pixel',
  'tracking',
  'bullet',
  'divider',
  'dot',
  'badge',
]);
const TRACKER_IMG_FILENAME_RE =
  /(?:^|\/)(?:1x1|0x0|spacer|blank|clear|pixel|beacon|px)\.(?:gif|png|jpe?g|webp|svg)$/i;
const LANG_CLASS_RE = /(?:^|\s)(?:language|lang)-([a-z0-9_+#.-]+)/i;
const GH_HIGHLIGHT_LANG_RE = /(?:^|\s)highlight-source-([a-z0-9_+#.-]+)/i;
const FENCE_LINE_RE = /^([ \t]*)(`{3,}|~{3,})(.*)$/;
const LIST_LINE_RE = /^([ \t]*)(?:[-*+]|\d+\.)\s+/;
const BLOCKQUOTE_LINE_RE = /^([ \t]*)>(?:\s|$)/;
const TABLE_LINE_RE = /^\|.*\|$/;
const FRONTMATTER_RE = /^---[ \t]*\n([\s\S]{1,2000}?)\n---[ \t]*(?:\n|$)/;
const FRONTMATTER_KV_RE = /^([A-Za-z0-9_-]+)[ \t]*:[ \t]*(.*)$/;
const MD_H1_RE = /^#[ \t]+(.+?)[ \t]*#*$/;

interface PageMeta {
  title: string;
  description: string;
  author?: string;
  site?: string;
}

interface JsonLdArticle {
  title?: string;
  body?: string;
  description?: string;
  author?: string;
  site?: string;
}

interface SpaCandidate {
  markdown: string;
  specific: boolean;
}

function isElementHidden(el: Element): boolean {
  if (el.hasAttribute('hidden') || el.hasAttribute('inert')) return true;
  if (el.localName === 'details' && !el.hasAttribute('open')) return true;
  const editable = el.getAttribute('contenteditable');
  if (editable != null && editable.trim().toLowerCase() !== 'false') return true;
  if (/^(?:textbox|searchbox|combobox|spinbutton)$/i.test(el.getAttribute('role')?.trim() || '')) return true;
  const ariaHidden = el.getAttribute('aria-hidden');
  if (ariaHidden && ariaHidden.toLowerCase() === 'true') return true;
  const id = el.id;
  if (id && OWN_EXTENSION_IDS.has(id)) return true;
  const style = (el.getAttribute('style') || '').toLowerCase();
  if (style) {
    if (/display\s*:\s*none/.test(style) || /visibility\s*:\s*hidden/.test(style)) {
      return true;
    }
  }
  // Detached parser output has no browsing context. Check the live document
  // before cloning because readers discard style attributes and class names.
  const view = el.ownerDocument.defaultView;
  if (el.isConnected && view) {
    try {
      const css = view.getComputedStyle(el);
      if (css.display === 'none' || css.visibility === 'hidden' || css.visibility === 'collapse' ||
          css.opacity === '0' || css.contentVisibility === 'hidden') return true;
    } catch {
      return true;
    }
  }
  return false;
}

// An interaction records only an action kind. Icons inside visible buttons
// are valid targets, while text extraction continues to skip button labels.
const INTERACTION_SKIP_TAGS = new Set([
  'form', 'input', 'select', 'textarea', 'option', 'iframe', 'embed', 'object', 'script', 'template', 'head',
]);

function hasHiddenOrSkippedAncestor(el: Element, excludedTags = SKIP_TAGS): boolean {
  let cur: Element | null = el;
  while (cur) {
    const tag = cur.tagName.toLowerCase();
    if (excludedTags.has(tag) || isElementHidden(cur)) return true;
    if (cur.assignedSlot) {
      cur = cur.assignedSlot;
      continue;
    }
    if (cur.parentElement) {
      if (cur.parentElement.shadowRoot) return true; // Unassigned light child.
      cur = cur.parentElement;
      continue;
    }
    const root = cur.getRootNode?.();
    if (root && typeof (root as ShadowRoot).host === 'object' && (root as ShadowRoot).host) {
      cur = (root as ShadowRoot).host;
      continue;
    }
    break;
  }
  return false;
}

function isExcludedNode(node: Node | null, excludedTags: Set<string>): boolean {
  if (!node || !node.isConnected || node.ownerDocument?.designMode?.toLowerCase() === 'on') return true;
  if (node.nodeType === Node.TEXT_NODE) {
    const slot = (node as Text).assignedSlot;
    if (slot) return hasHiddenOrSkippedAncestor(slot, excludedTags);
    if (node.parentElement?.shadowRoot) return true;
  }
  const el = node.nodeType === Node.ELEMENT_NODE
    ? node as Element
    : node.parentElement || (node.parentNode as ShadowRoot | null)?.host;
  return !el || hasHiddenOrSkippedAncestor(el, excludedTags);
}

// A short visit may end before full article extraction. Only count a single,
// explicit article, in a bounded idle pass. Do not retain text or fetch a URL.
export function estimateArticle(doc: Document): ArticleEstimate | undefined {
  const articles = doc.getElementsByTagName('article');
  if (articles.length > 1) return;
  const root = articles[0] || doc.querySelector('[itemprop=articleBody]');
  if (!root || isExcludedContentNode(root) || root.shadowRoot) return;
  const observed_at_ms = Date.now();
  const until = performance.now() + 5;
  const cap = 64_000;
  const pieces: string[] = [];
  let size = 0, nodes = 0, truncated = false;
  // Iterative traversal, skipping hidden, non-content and editable subtrees.
  let node: Node | null = root.firstChild;
  while (node) {
    if (size >= cap || ++nodes > 1200 || (nodes % 8 === 0 && performance.now() > until)) {
      truncated = true;
      break;
    }
    if (node.nodeType === Node.TEXT_NODE) {
      const part = (node as Text).substringData(0, cap - size);
      if ((node as Text).length > part.length) truncated = true;
      pieces.push(part);
      size += part.length;
    } else if (node instanceof Element && node.firstChild && !node.shadowRoot
        && !SKIP_TAGS.has(node.localName) && !BOILERPLATE_TAGS.has(node.localName)
        && !isElementHidden(node)) {
      node = node.firstChild;
      continue;
    }
    while (node && node !== root && !node.nextSibling) node = node.parentNode;
    if (!node || node === root) break;
    node = node.nextSibling;
  }
  const counts = readingLength(pieces.join(' '));
  return counts.han_chars || counts.latin_words ? { ...counts, observed_at_ms, truncated } : undefined;
}

export function isExcludedInteractionNode(node: Node | null): boolean {
  return isExcludedNode(node, INTERACTION_SKIP_TAGS);
}

export function isExcludedContentNode(node: Node | null): boolean {
  return isExcludedNode(node, SKIP_TAGS);
}

export function isExcludedSelection(selection: Selection | null): boolean {
  if (!selection || selection.isCollapsed || !selection.rangeCount) return true;
  try {
    for (let i = 0; i < selection.rangeCount; i++) {
      const range = selection.getRangeAt(i);
      if (isExcludedContentNode(range.startContainer) || isExcludedContentNode(range.endContainer)) return true;
      const root = range.commonAncestorContainer;
      if (root.nodeType === Node.TEXT_NODE) continue;
      // Checking the endpoints alone can capture an entire editor in the middle.
      const walker = root.ownerDocument!.createTreeWalker(root, NodeFilter.SHOW_ELEMENT, {
        acceptNode: (node) => range.intersectsNode(node) ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_REJECT,
      });
      for (let node = walker.nextNode(); node; node = walker.nextNode()) {
        const el = node as Element;
        if (el.shadowRoot || SKIP_TAGS.has(el.tagName.toLowerCase()) || isElementHidden(el)) return true;
      }
    }
    return false;
  } catch {
    return true;
  }
}

function looksLikeHtmlDocument(text: string): boolean {
  const head = (text || '').trimStart().slice(0, 256).toLowerCase();
  return (
    head.startsWith('<!doctype html') ||
    head.startsWith('<html') ||
    head.startsWith('<head') ||
    head.startsWith('<body')
  );
}

export function normalizeMarkdown(raw: string): string {
  const lines = (raw || '').replace(/\r\n?/g, '\n').split('\n');
  const out: string[] = [];
  let inFence = false;
  let fenceChar = '';
  let fenceLen = 0;

  for (const ln of lines) {
    if (inFence) {
      out.push(ln.trimEnd());
      const fm = FENCE_LINE_RE.exec(ln);
      if (fm && fm[2][0] === fenceChar && fm[2].length >= fenceLen && !fm[3].trim()) {
        inFence = false;
        fenceChar = '';
        fenceLen = 0;
      }
      continue;
    }

    const fm = FENCE_LINE_RE.exec(ln);
    if (fm) {
      inFence = true;
      fenceChar = fm[2][0];
      fenceLen = fm[2].length;
      const lead = fm[1].replace(/\t/g, '  ');
      const info = fm[3].trim();
      out.push(`${lead}${fm[2]}${info}`);
      continue;
    }

    const expanded = ln.replace(/\t/g, '  ').trimEnd();
    if (!expanded.trim()) {
      if (out.length > 0 && out[out.length - 1] !== '') {
        out.push('');
      }
      continue;
    }

    if (LIST_LINE_RE.test(expanded)) {
      const leadLen = expanded.length - expanded.trimStart().length;
      const body = expanded.slice(leadLen).replace(/[ \t]{2,}/g, ' ');
      out.push(`${' '.repeat(leadLen)}${body}`);
      continue;
    }

    if (BLOCKQUOTE_LINE_RE.test(expanded)) {
      const leadLen = expanded.length - expanded.trimStart().length;
      out.push(`${' '.repeat(leadLen)}${expanded.slice(leadLen).trimEnd()}`);
      continue;
    }

    const stripped = expanded.trim();
    if (TABLE_LINE_RE.test(stripped)) {
      out.push(stripped);
      continue;
    }

    // Preserve indented continuation lines inside list items (including after blank lines)
    let prevNonEmpty = '';
    for (let i = out.length - 1; i >= 0; i--) {
      if (out[i]) {
        prevNonEmpty = out[i];
        break;
      }
    }
    if (
      expanded.startsWith('  ') &&
      prevNonEmpty &&
      (LIST_LINE_RE.test(prevNonEmpty) || prevNonEmpty.startsWith('  '))
    ) {
      const leadLen = expanded.length - expanded.trimStart().length;
      const body = expanded.slice(leadLen).replace(/[ \t]{2,}/g, ' ');
      out.push(`${' '.repeat(leadLen)}${body}`);
      continue;
    }

    const clean = stripped.replace(/[ \t]{2,}/g, ' ');
    const isStructural =
      clean.startsWith('#') ||
      clean.startsWith('>') ||
      clean.startsWith('|') ||
      clean === '---' ||
      clean === '***' ||
      clean === '___' ||
      LIST_LINE_RE.test(clean);
    if (!isStructural && out.length > 0 && out[out.length - 1] === clean && clean.length < 80) {
      continue;
    }
    out.push(clean);
  }

  return out
    .join('\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim();
}

function resolveDocumentBaseUrl(doc: Document | null | undefined, pageUrl: string): string {
  const cleanPage = (pageUrl || '').trim();
  const baseHref = doc?.querySelector?.('base[href]')?.getAttribute('href')?.trim() || '';
  if (baseHref) {
    try {
      const resolved = cleanPage ? new URL(baseHref, cleanPage) : new URL(baseHref);
      if (resolved.protocol === 'https:' || resolved.protocol === 'http:') {
        return resolved.href;
      }
    } catch {
      // Fall back to pageUrl
    }
  }
  if (cleanPage) return cleanPage;
  const docUrl = (doc?.URL || '').trim();
  if (/^https?:\/\//i.test(docUrl)) return docUrl;
  return '';
}

function resolveSafeUrl(rawHref: string | null, baseUrl: string, opts: { httpsOnly?: boolean } = {}): string | null {
  const href = (rawHref || '').trim();
  if (!href || href.startsWith('#')) return null;
  if (/[\x00-\x1f\x7f]/.test(href)) return null;

  const schemeMatch = /^([a-z][a-z0-9+.-]*:)/i.exec(href);
  if (schemeMatch && UNSAFE_URL_SCHEMES.has(schemeMatch[1].toLowerCase())) {
    return null;
  }

  let parsed: URL;
  try {
    parsed = baseUrl ? new URL(href, baseUrl) : new URL(href);
  } catch {
    return null;
  }
  if (opts.httpsOnly) {
    if (parsed.protocol !== 'https:') return null;
  } else if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') {
    return null;
  }
  if (!parsed.hostname) return null;
  return sanitizeArticleUrl(parsed).replace(/ /g, '%20').replace(/\(/g, '%28').replace(/\)/g, '%29');
}

function wrapInlineMarker(marker: string, inner: string): string {
  if (!inner || !inner.trim()) return inner;
  const lead = inner.match(/^\s*/)?.[0] || '';
  const trail = inner.match(/\s*$/)?.[0] || '';
  const core = inner.trim();
  if (!core) return inner;
  return `${lead}${marker}${core}${marker}${trail}`;
}

function formatInlineCode(raw: string): string {
  const cleaned = raw.replace(/\s+/g, ' ').trim();
  if (!cleaned) return '';
  let maxRun = 0;
  for (const m of cleaned.matchAll(/`+/g)) {
    if (m[0].length > maxRun) maxRun = m[0].length;
  }
  const fence = '`'.repeat(maxRun + 1);
  if (cleaned.startsWith('`') || cleaned.endsWith('`')) {
    return `${fence} ${cleaned} ${fence}`;
  }
  return `${fence}${cleaned}${fence}`;
}

function renderedChildren(node: Node): Node[] {
  if (node.nodeType === Node.ELEMENT_NODE) {
    const el = node as Element;
    if (el.shadowRoot) return Array.from(el.shadowRoot.childNodes);
    if (el.localName === 'slot' && typeof (el as HTMLSlotElement).assignedNodes === 'function') {
      const assigned = (el as HTMLSlotElement).assignedNodes({ flatten: true });
      if (assigned.length) return assigned;
    }
  }
  return Array.from(node.childNodes);
}

function extractRawCodeText(node: Node): string {
  if (node.nodeType === Node.TEXT_NODE) {
    return node.textContent || '';
  }
  if (node.nodeType !== Node.ELEMENT_NODE && node.nodeType !== Node.DOCUMENT_FRAGMENT_NODE) {
    return '';
  }
  if (node.nodeType === Node.ELEMENT_NODE) {
    const el = node as Element;
    const tag = el.tagName.toLowerCase();
    if (tag === 'br') return '\n';
    if (SKIP_TAGS.has(tag) || isElementHidden(el)) return '';
  }
  const parts: string[] = [];
  for (const ch of renderedChildren(node)) {
    parts.push(extractRawCodeText(ch));
  }
  return parts.join('');
}

function detectCodeLanguage(preEl: Element): string {
  const codeEl = preEl.querySelector('code');
  const candidates: Array<Element | null> = [
    codeEl,
    preEl,
    preEl.closest?.('[class*="highlight-source-"]') ?? null,
    preEl.parentElement,
  ];
  for (const el of candidates) {
    if (!el) continue;
    for (const attr of ['data-lang', 'data-language', 'data-code-language']) {
      const val = (el.getAttribute(attr) || '').trim();
      if (val && /^[a-z0-9_+#.-]{1,32}$/i.test(val)) {
        return val.toLowerCase();
      }
    }
    const cls = typeof el.className === 'string' ? el.className : el.getAttribute('class') || '';
    if (cls) {
      const m = LANG_CLASS_RE.exec(cls) ?? /(?:^|\s)brush:\s*([a-z0-9_+#.-]{1,32})(?:\s|$)/i.exec(cls);
      if (m) return m[1].toLowerCase();
      const gm = GH_HIGHLIGHT_LANG_RE.exec(cls);
      if (gm) return gm[1].toLowerCase();
    }
  }
  return '';
}

function parsePxDimension(el: Element, key: 'width' | 'height'): number | null {
  const attrVal = (el.getAttribute(key) || '').trim().toLowerCase();
  if (attrVal) {
    const m = /^(\d+(?:\.\d+)?)(?:px)?$/.exec(attrVal);
    if (m) {
      const n = Number(m[1]);
      if (Number.isFinite(n)) return n;
    }
  }
  const style = el.getAttribute('style') || '';
  if (style) {
    const re =
      key === 'width'
        ? /(?:^|;)\s*width\s*:\s*(\d+(?:\.\d+)?)\s*px\b/i
        : /(?:^|;)\s*height\s*:\s*(\d+(?:\.\d+)?)\s*px\b/i;
    const sm = re.exec(style);
    if (sm) {
      const n = Number(sm[1]);
      if (Number.isFinite(n)) return n;
    }
  }
  return null;
}

function safeImageSource(el: Element, baseUrl: string): string {
  const role = (el.getAttribute('role') || '').trim().toLowerCase();
  if (role === 'presentation' || role === 'none') return '';
  const alt = (el.getAttribute('alt') || '').replace(/\s+/g, ' ').trim();
  if (alt.length < 2) return '';

  const w = parsePxDimension(el, 'width');
  const h = parsePxDimension(el, 'height');
  if ((w !== null && w <= 3) || (h !== null && h <= 3)) return '';
  if (w !== null && h !== null && w <= 24 && h <= 24) return '';

  let src = (el.getAttribute('src') || '').trim();
  if (!src || src.toLowerCase().startsWith('data:')) {
    for (const lazyAttr of ['data-src', 'data-original', 'data-lazy-src']) {
      const cand = (el.getAttribute(lazyAttr) || '').trim();
      if (cand && !cand.toLowerCase().startsWith('data:')) {
        src = cand;
        break;
      }
    }
  }

  const safeSrc = resolveSafeUrl(src, baseUrl, { httpsOnly: true });
  if (!safeSrc) return '';
  try {
    const pathname = new URL(safeSrc).pathname;
    if (TRACKER_IMG_FILENAME_RE.test(pathname)) return '';
  } catch {
    return '';
  }

  if (DECORATIVE_ALT_WORDS.has(alt.toLowerCase()) && (w === null || w < 48) && (h === null || h < 48)) {
    return '';
  }

  return safeSrc;
}

function renderImageElement(el: Element, baseUrl: string): string {
  const safeSrc = safeImageSource(el, baseUrl);
  if (!safeSrc) return '';
  const alt = (el.getAttribute('alt') || '').replace(/\s+/g, ' ').trim();
  const cleanAlt = redactInlineSecrets(alt)
    .replace(/\[/g, '\\[')
    .replace(/\]/g, '\\]')
    .slice(0, 200);
  return `![${cleanAlt}](${safeSrc})`;
}

function cellAlignment(cell: Element): 'left' | 'center' | 'right' | '' {
  const align = (cell.getAttribute('align') || '').trim().toLowerCase();
  if (align === 'left' || align === 'center' || align === 'right') return align;
  const style = cell.getAttribute('style') || '';
  const m = /text-align\s*:\s*(left|center|right)\b/i.exec(style);
  if (m) return m[1].toLowerCase() as 'left' | 'center' | 'right';
  return '';
}

function collectDirectTableRows(tableEl: Element): { rows: Element[]; hasTh: boolean } {
  const rows: Element[] = [];
  let hasTh = false;
  const visit = (parent: Element): void => {
    for (const ch of Array.from(parent.children)) {
      if (isElementHidden(ch)) continue;
      const tag = ch.tagName.toLowerCase();
      if (tag === 'tr') {
        rows.push(ch);
        if (Array.from(ch.children).some((c) => c.tagName.toLowerCase() === 'th')) {
          hasTh = true;
        }
      } else if (tag === 'thead' || tag === 'tbody' || tag === 'tfoot') {
        visit(ch);
      }
    }
  };
  visit(tableEl);
  return { rows, hasTh };
}

function findLeadingCheckbox(liEl: Element): { checked: boolean; inputEl: Element } | null {
  const checkNodeList = (parent: Element): { checked: boolean; inputEl: Element } | null => {
    for (const ch of Array.from(parent.childNodes)) {
      if (ch.nodeType === Node.TEXT_NODE) {
        if ((ch.textContent || '').trim()) return null;
        continue;
      }
      if (ch.nodeType !== Node.ELEMENT_NODE) continue;
      const el = ch as Element;
      const tag = el.tagName.toLowerCase();
      if (isElementHidden(el)) continue;
      if (tag === 'input' && (el.getAttribute('type') || '').toLowerCase() === 'checkbox') {
        const checked = el.hasAttribute('checked');
        return { checked, inputEl: el };
      }
      if (tag === 'p' || tag === 'label' || tag === 'span' || tag === 'div') {
        return checkNodeList(el);
      }
      return null;
    }
    return null;
  };
  return checkNodeList(liEl);
}

export function extractCleanMarkdownFromRoot(
  root: Node | null | undefined,
  opts: { stripBoilerplate?: boolean; baseUrl?: string } = {},
): string {
  if (!root) return '';
  if (root.nodeType === Node.ELEMENT_NODE && hasHiddenOrSkippedAncestor(root as Element)) return '';
  const stripBoilerplate = opts.stripBoilerplate !== false;
  const ownerDoc = root.nodeType === Node.DOCUMENT_NODE ? (root as Document) : root.ownerDocument;
  const baseUrl = resolveDocumentBaseUrl(ownerDoc, opts.baseUrl || '');
  const consumedCheckboxes = new WeakSet<Element>();

  const walkChildren = (parent: Node): string => {
    const parts: string[] = [];
    for (const child of renderedChildren(parent)) {
      const piece = walk(child);
      if (piece) parts.push(piece);
    }
    return parts.join('');
  };

  const renderTable = (tableEl: Element): string => {
    const { rows, hasTh } = collectDirectTableRows(tableEl);
    const role = (tableEl.getAttribute('role') || '').trim().toLowerCase();
    if ((role === 'presentation' || role === 'none') && !hasTh) {
      return `\n\n${walkChildren(tableEl).trim()}\n\n`;
    }
    if (rows.length === 0) return '';

    const parsedRows: Array<Array<{ text: string; align: 'left' | 'center' | 'right' | '' }>> = [];
    for (const tr of rows) {
      const cells: Array<{ text: string; align: 'left' | 'center' | 'right' | '' }> = [];
      for (const cell of Array.from(tr.children)) {
        const ctag = cell.tagName.toLowerCase();
        if (ctag !== 'td' && ctag !== 'th') continue;
        const rawCell = isElementHidden(cell) ? '' : walkChildren(cell);
        const cellLines = rawCell
          .replace(/\r\n?/g, '\n')
          .split('\n')
          .map((ln) => ln.replace(/[ \t]+/g, ' ').trim())
          .filter(Boolean);
        const escaped = cellLines.join('<br>').replace(/(?<!\\)\|/g, '\\|');
        cells.push({ text: escaped, align: cellAlignment(cell) });
      }
      if (cells.length > 0) parsedRows.push(cells);
    }

    if (parsedRows.length === 0 || parsedRows.every((r) => r.every((c) => !c.text))) {
      return '';
    }

    const colCount = Math.max(...parsedRows.map((r) => r.length));
    const padRow = (r: Array<{ text: string; align: 'left' | 'center' | 'right' | '' }>) => {
      const padded = [...r];
      while (padded.length < colCount) padded.push({ text: '', align: '' });
      return padded;
    };

    const header = padRow(parsedRows[0]);
    const second = parsedRows.length > 1 ? padRow(parsedRows[1]) : null;
    const aligns: string[] = [];
    for (let i = 0; i < colCount; i++) {
      const al = header[i].align || second?.[i]?.align || '';
      if (al === 'left') aligns.push(':---');
      else if (al === 'center') aligns.push(':---:');
      else if (al === 'right') aligns.push('---:');
      else aligns.push('---');
    }

    const mdLines: string[] = [
      `| ${header.map((c) => c.text).join(' | ')} |`,
      `| ${aligns.join(' | ')} |`,
    ];
    for (let i = 1; i < parsedRows.length; i++) {
      const row = padRow(parsedRows[i]);
      mdLines.push(`| ${row.map((c) => c.text).join(' | ')} |`);
    }
    return `\n\n${mdLines.join('\n')}\n\n`;
  };

  const renderList = (listEl: Element, indent: string): string => {
    if (isElementHidden(listEl)) return '';
    const ordered = listEl.tagName.toLowerCase() === 'ol';
    const rawStart = ordered ? Number.parseInt(listEl.getAttribute('start') || '', 10) : 1;
    let idx = Number.isFinite(rawStart) && rawStart > 0 ? rawStart : 1;
    const lines: string[] = [];

    for (const ch of Array.from(listEl.children)) {
      const ctag = ch.tagName.toLowerCase();
      if (ctag === 'ul' || ctag === 'ol') {
        const nested = renderList(ch, `${indent}  `);
        if (nested) lines.push(nested);
        continue;
      }
      if (ctag !== 'li') {
        const piece = walk(ch).trim();
        if (piece) lines.push(`${indent}${piece}`);
        continue;
      }
      if (isElementHidden(ch)) continue;

      const cb = findLeadingCheckbox(ch);
      if (cb) consumedCheckboxes.add(cb.inputEl);

      let marker: string;
      let childIndent: string;
      if (cb) {
        marker = cb.checked ? '- [x] ' : '- [ ] ';
        childIndent = `${indent}  `;
      } else if (ordered) {
        marker = `${idx}. `;
        idx += 1;
        childIndent = `${indent}${' '.repeat(marker.length)}`;
      } else {
        marker = '- ';
        childIndent = `${indent}  `;
      }

      const textParts: string[] = [];
      const nestedBlocks: string[] = [];
      for (const itemChild of Array.from(ch.childNodes)) {
        if (itemChild.nodeType === Node.ELEMENT_NODE) {
          const itag = (itemChild as Element).tagName.toLowerCase();
          if (itag === 'ul' || itag === 'ol') {
            const sub = renderList(itemChild as Element, childIndent);
            if (sub) nestedBlocks.push(sub);
            continue;
          }
        }
        const piece = walk(itemChild);
        if (piece) textParts.push(piece);
      }

      const body = normalizeMarkdown(textParts.join(''));
      if (body) {
        const bodyLines = body.split('\n');
        lines.push(`${indent}${marker}${bodyLines[0]}`);
        for (let i = 1; i < bodyLines.length; i++) {
          const extra = bodyLines[i];
          lines.push(extra.trim() ? `${childIndent}${extra}` : '');
        }
      } else if (nestedBlocks.length > 0 || cb) {
        lines.push(`${indent}${marker}`.trimEnd());
      }
      lines.push(...nestedBlocks);
    }

    const joined = lines.join('\n').replace(/^\n+|\n+$/g, '');
    if (!joined) return '';
    return indent ? joined : `\n\n${joined}\n\n`;
  };

  const walk = (node: Node): string => {
    if (node.nodeType === Node.TEXT_NODE) {
      return (node.textContent || '').replace(/\s+/g, ' ');
    }
    if (node.nodeType === Node.DOCUMENT_FRAGMENT_NODE) {
      return walkChildren(node);
    }
    if (node.nodeType !== Node.ELEMENT_NODE) return '';
    const el = node as Element;
    const tag = el.tagName.toLowerCase();
    if (tag === 'input' && consumedCheckboxes.has(el)) return '';
    if (SKIP_TAGS.has(tag)) return '';
    if (stripBoilerplate && BOILERPLATE_TAGS.has(tag)) return '';
    if (isElementHidden(el)) return '';

    if (tag === 'img') {
      return renderImageElement(el, baseUrl);
    }
    if (tag === 'pre') {
      const code = extractRawCodeText(el).replace(/\r\n?/g, '\n').replace(/^\n+|\n+$/g, '');
      if (!code.trim()) return '';
      const lang = detectCodeLanguage(el);
      let maxTicks = 0;
      for (const m of code.matchAll(/`+/g)) {
        if (m[0].length > maxTicks) maxTicks = m[0].length;
      }
      const fence = '`'.repeat(Math.max(3, maxTicks + 1));
      return `\n\n${fence}${lang}\n${code.trimEnd()}\n${fence}\n\n`;
    }
    if (tag === 'code') {
      return formatInlineCode(extractRawCodeText(el));
    }
    if (tag === 'br') {
      return '\n';
    }
    if (tag === 'hr') {
      return '\n\n---\n\n';
    }
    if (tag === 'table') {
      return renderTable(el);
    }
    if (tag === 'ul' || tag === 'ol') {
      return renderList(el, '');
    }

    const inner = walkChildren(el);

    switch (tag) {
      case 'strong':
      case 'b':
        return wrapInlineMarker('**', inner);
      case 'em':
      case 'i':
        return wrapInlineMarker('*', inner);
      case 'del':
      case 's':
      case 'strike':
        return wrapInlineMarker('~~', inner);
      case 'a': {
        const label = inner.replace(/\s+/g, ' ').trim();
        if (!label) return '';
        const safeHref = resolveSafeUrl(el.getAttribute('href'), baseUrl, { httpsOnly: false });
        if (safeHref && safeHref !== label && label.length <= 240) {
          const lead = /^\s/.test(inner) ? ' ' : '';
          const trail = /\s$/.test(inner) ? ' ' : '';
          return `${lead}[${label}](${safeHref})${trail}`;
        }
        return inner;
      }
      default:
        break;
    }

    const trimmed = inner.trim();
    if (!trimmed) return '';

    switch (tag) {
      case 'h1':
      case 'h2':
      case 'h3':
      case 'h4':
      case 'h5':
      case 'h6': {
        const level = Number(tag[1]);
        const single = trimmed.replace(/\s+/g, ' ').trim();
        return `\n\n${'#'.repeat(level)} ${single}\n\n`;
      }
      case 'p':
      case 'div':
      case 'section':
      case 'article':
      case 'main':
      case 'header':
      case 'figcaption':
      case 'figure':
      case 'dl':
      case 'dt':
      case 'dd':
        return `\n\n${trimmed}\n\n`;
      case 'blockquote': {
        const normInner = normalizeMarkdown(trimmed);
        if (!normInner) return '';
        const bq = normInner
          .split('\n')
          .map((ln) => (ln.trim() ? `> ${ln}` : '>'))
          .join('\n');
        return `\n\n${bq}\n\n`;
      }
      case 'li':
        return `\n- ${trimmed}`;
      default:
        return inner;
    }
  };

  return redactInlineSecrets(normalizeMarkdown(walk(root)));
}

function restoreDefuddleSemantics(parsedDoc: Document, sourceDoc?: Document): void {
  if (!sourceDoc) return;

  // 1. Restore Defuddle-demoted H1 (Defuddle rewrites <h1> -> <h2>)
  if (!parsedDoc.querySelector('h1')) {
    const visibleH1Texts = new Set<string>();
    for (const h1 of Array.from(sourceDoc.querySelectorAll('h1'))) {
      if (hasHiddenOrSkippedAncestor(h1)) continue;
      const txt = (h1.textContent || '').replace(/\s+/g, ' ').trim().toLowerCase();
      if (txt) visibleH1Texts.add(txt);
    }
    if (visibleH1Texts.size > 0) {
      const firstH2 = parsedDoc.querySelector('h2');
      if (firstH2) {
        const h2Text = (firstH2.textContent || '').replace(/\s+/g, ' ').trim().toLowerCase();
        if (visibleH1Texts.has(h2Text)) {
          const promoted = parsedDoc.createElement('h1');
          while (firstH2.firstChild) {
            promoted.appendChild(firstH2.firstChild);
          }
          firstH2.replaceWith(promoted);
        }
      }
    }
  }

  // 2. Restore `<ol start="N">` stripped by Defuddle's attribute sanitizer
  const olStartByFirstItem = new Map<string, string>();
  for (const ol of Array.from(sourceDoc.querySelectorAll('ol[start]'))) {
    if (hasHiddenOrSkippedAncestor(ol)) continue;
    const startVal = (ol.getAttribute('start') || '').trim();
    if (!/^\d+$/.test(startVal) || Number(startVal) <= 1) continue;
    const firstLi = ol.querySelector(':scope > li');
    const key = (firstLi?.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 120).toLowerCase();
    if (key && !olStartByFirstItem.has(key)) {
      olStartByFirstItem.set(key, startVal);
    }
  }
  if (olStartByFirstItem.size > 0) {
    for (const ol of Array.from(parsedDoc.querySelectorAll('ol'))) {
      if (ol.hasAttribute('start')) continue;
      const firstLi = ol.querySelector(':scope > li');
      const key = (firstLi?.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 120).toLowerCase();
      const restored = key ? olStartByFirstItem.get(key) : undefined;
      if (restored) ol.setAttribute('start', restored);
    }
  }
}

function htmlToCleanMarkdown(html: string, baseUrl = '', sourceDoc?: Document): string {
  const parser = new DOMParser();
  const doc = parser.parseFromString(html, 'text/html');
  restoreDefuddleSemantics(doc, sourceDoc);
  return extractCleanMarkdownFromRoot(doc.body, { stripBoilerplate: false, baseUrl });
}

function countWords(text: string): number {
  const cjk = (text.match(/[\u4e00-\u9fff]/g) || []).length;
  const latin = (text.replace(/[\u4e00-\u9fff]+/g, ' ').match(/[A-Za-z0-9_]+/g) || []).length;
  return cjk + latin;
}

/** The cap applies to the selected extraction. It says nothing about unread
 * frames, virtualized content, or text that a reader omitted upstream. */
export function articleBody(raw: string, source: ExtractedArticle['contentSource']) {
  const clean = redactInlineSecrets(raw).trim();
  const truncated = clean.length > MAX_EXTRACTED_CHARS;
  const markdown = truncated
    ? clean.slice(0, MAX_EXTRACTED_CHARS).replace(/[\uD800-\uDBFF]$/, '').trimEnd()
    : clean;
  return {
    markdown,
    contentSource: markdown ? source : 'empty' as const,
    originalChars: clean.length,
    truncated,
    wordCount: countWords(markdown),
  };
}

function articleMeta(title: string, author?: string, site?: string) {
  const clean = (s: string) => redactInlineSecrets(s).replace(/\s+/g, ' ').trim().slice(0, 220);
  return { title: clean(title), author: author ? clean(author) : undefined, site: site ? clean(site) : undefined };
}

function summarize(markdown: string): string {
  const firstPara = markdown
    .split(/\n{2,}/)
    .map((p) => p.replace(/^#+\s+/, '').trim())
    .find((p) => p.length >= 24 && !p.startsWith('```') && !p.startsWith('~~~') && !p.startsWith('|'));
  const base = (firstPara || markdown).replace(/\s+/g, ' ').trim();
  return base.length > 260 ? `${base.slice(0, 259)}…` : base;
}

function looksLikeCodeOrScriptLeak(text: string): boolean {
  const sample = text.trim();
  if (!sample) return true;
  const unfenced = sample.replace(/```[\s\S]*?```/g, ' ').replace(/~~~[\s\S]*?~~~/g, ' ').trim();
  if (!unfenced) return false;
  if (
    /(?:window\.__INITIAL_STATE__|__NEXT_DATA__|self\.__next_f\.push|webpackChunk|@media\s*\([^)]+\)\s*\{|function\s*\([^)]*\)\s*\{[^}]{20,}\})/.test(
      unfenced,
    )
  ) {
    return true;
  }
  const braces = (unfenced.match(/[{}]/g) || []).length;
  if (unfenced.length >= 120 && braces / unfenced.length > 0.08 && !/[\u4e00-\u9fff]{10,}/.test(unfenced)) {
    return true;
  }
  return false;
}

function parseFrontmatter(raw: string): { meta: Record<string, string>; body: string } {
  const m = FRONTMATTER_RE.exec(raw);
  if (!m) return { meta: {}, body: raw };
  const meta: Record<string, string> = {};
  let matched = 0;
  for (const line of m[1].split('\n')) {
    const s = line.trim();
    if (!s || s.startsWith('#')) continue;
    const kvm = FRONTMATTER_KV_RE.exec(s);
    if (!kvm) continue;
    matched += 1;
    const key = kvm[1].trim().toLowerCase();
    let val = kvm[2].trim();
    if (val.length >= 2 && val[0] === val[val.length - 1] && (val[0] === '"' || val[0] === "'")) {
      val = val.slice(1, -1).trim();
    }
    if (val && !(key in meta)) meta[key] = val;
  }
  if (matched === 0) return { meta: {}, body: raw };
  return { meta, body: raw.slice(m[0].length) };
}

function firstMarkdownHeading(md: string): string {
  let inFence = false;
  for (const ln of md.split('\n')) {
    const s = ln.trim();
    if (s.startsWith('```') || s.startsWith('~~~')) {
      inFence = !inFence;
      continue;
    }
    if (inFence) continue;
    const m = MD_H1_RE.exec(s);
    if (m) return m[1].trim();
  }
  return '';
}

function buildNativeMarkdownArticle(
  rawMarkdown: string,
  meta: PageMeta,
  source: 'native_document' | 'embedded_markdown' | 'alternate_markdown',
  markdownSourceUrl?: string,
): ExtractedArticle | null {
  if (!rawMarkdown || looksLikeHtmlDocument(rawMarkdown)) return null;
  const text = rawMarkdown.replace(/\r\n?/g, '\n');
  const { meta: fm, body } = parseFrontmatter(text);
  const extracted = articleBody(normalizeMarkdown(body), source);
  const safe = extracted.markdown;
  if (safe.length < 40 || looksLikeCodeOrScriptLeak(safe)) return null;

  const h1Title = firstMarkdownHeading(safe);
  const summarySrc = fm.description || fm.summary || meta.description || summarize(safe);
  return {
    ...articleMeta(fm.title || h1Title || meta.title, fm.author || meta.author, fm.site || fm.site_name || meta.site),
    ...extracted,
    summary: redactInlineSecrets(summarySrc).replace(/\s+/g, ' ').trim().slice(0, 280),
    format: 'markdown',
    extractor: 'native_markdown',
    ...(markdownSourceUrl ? { markdownSourceUrl } : {}),
  };
}

const PRIVATE_HOST_SUFFIXES = [
  '.local',
  '.localhost',
  '.internal',
  '.lan',
  '.home',
  '.corp',
  '.intranet',
  '.arpa',
];

const BENIGN_TRACKING_PARAM_KEYS = new Set([
  'fbclid',
  'gclid',
  'dclid',
  'msclkid',
  'mc_cid',
  'mc_eid',
  'yclid',
  'spm',
  'spm_id_from',
  'vd_source',
  'from',
  'isappinstalled',
  'share_source',
  'ref',
  'ref_src',
  'ref_url',
]);

function isBenignTrackingParam(key: string, value: string): boolean {
  if (containsInlineSecret(value)) return false;
  const kl = key.toLowerCase();
  return kl.startsWith('utm_') || BENIGN_TRACKING_PARAM_KEYS.has(kl);
}

function isUrlEligibleForPublicNativeFetch(
  rawUrl: string,
  blockedDomains: string[] = [],
  opts: { allowTrackingParams?: boolean } = {},
): boolean {
  if (!rawUrl || isDomainBlocked(rawUrl, blockedDomains)) return false;
  let parsed: URL;
  try {
    parsed = new URL(rawUrl);
  } catch {
    return false;
  }
  if (parsed.protocol !== 'https:') return false;
  if (parsed.username || parsed.password) return false;
  const safe = new URL(sanitizeArticleUrl(parsed));
  if (parsed.pathname !== safe.pathname || parsed.hash !== safe.hash) return false;
  if (parsed.port && parsed.port !== '443') return false;
  const host = parsed.hostname.toLowerCase().replace(/\.$/, '');
  if (!host || !host.includes('.') || PRIVATE_HOST_SUFFIXES.some((sfx) => host.endsWith(sfx))) {
    return false;
  }
  for (const [k, v] of parsed.searchParams.entries()) {
    if (opts.allowTrackingParams && isBenignTrackingParam(k, v)) {
      continue;
    }
    if (isSensitiveQueryParam(k, v)) return false;
  }
  return true;
}

export function findSameOriginMarkdownAlternates(
  doc: Document,
  pageUrl: string,
  blockedDomains: string[] = [],
): string[] {
  if (!isUrlEligibleForPublicNativeFetch(pageUrl, blockedDomains, { allowTrackingParams: true })) {
    return [];
  }
  let pageParsed: URL;
  try {
    pageParsed = new URL(pageUrl);
  } catch {
    return [];
  }

  const out: string[] = [];
  const links = Array.from(doc.querySelectorAll('link[rel][href]'));
  for (const link of links) {
    if (!acceptsEmbeddedSource(link)) continue;
    const relTokens = (link.getAttribute('rel') || '')
      .toLowerCase()
      .split(/\s+/)
      .filter(Boolean);
    if (!relTokens.includes('alternate')) continue;
    const media = (link.getAttribute('type') || '').split(';', 1)[0].trim().toLowerCase();
    if (!MARKDOWN_MEDIA_TYPES.has(media)) continue;
    const href = (link.getAttribute('href') || '').trim();
    if (!href) continue;

    let resolved: URL;
    try {
      // Resolve strictly against pageUrl (never <base href>) to prevent base-tag origin hijacking
      resolved = new URL(href, pageUrl);
    } catch {
      continue;
    }
    if (resolved.protocol !== 'https:') continue;
    if (resolved.origin !== pageParsed.origin) continue;
    if (resolved.hash || resolved.href === pageParsed.href) continue;
    if (!isUrlEligibleForPublicNativeFetch(resolved.href, blockedDomains)) continue;
    if (!out.includes(resolved.href)) {
      out.push(resolved.href);
      if (out.length >= 4) break;
    }
  }
  return out;
}

function isMarkdownDocumentPath(rawUrl: string): boolean {
  try {
    const pathname = new URL(rawUrl).pathname.toLowerCase();
    return /\.(?:md|markdown|mdx)$/.test(pathname);
  } catch {
    return false;
  }
}

function acceptsEmbeddedSource(node: Element): boolean {
  const parent = node.parentElement;
  return Boolean(parent && (parent.localName === 'head' || !hasHiddenOrSkippedAncestor(parent)) &&
    !node.hasAttribute('hidden') && !node.hasAttribute('inert') && node.getAttribute('aria-hidden') !== 'true');
}

function extractSyncNativeMarkdown(doc: Document, url: string, meta: PageMeta): ExtractedArticle | null {
  const ctype = (doc.contentType || '').split(';', 1)[0].trim().toLowerCase();
  const isMdPath = isMarkdownDocumentPath(url);

  // 1. Direct `text/markdown` document or raw `.md` file rendered by browser as single <pre>
  if (MARKDOWN_MEDIA_TYPES.has(ctype) || isMdPath) {
    const bodyChildren = doc.body ? Array.from(doc.body.children) : [];
    if (bodyChildren.length === 1 && bodyChildren[0].tagName.toLowerCase() === 'pre' &&
        !hasHiddenOrSkippedAncestor(bodyChildren[0])) {
      const built = buildNativeMarkdownArticle(extractRawCodeText(bodyChildren[0]), meta, 'native_document');
      if (built) return built;
    }
    if (MARKDOWN_MEDIA_TYPES.has(ctype) && doc.body && !hasHiddenOrSkippedAncestor(doc.body)) {
      const built = buildNativeMarkdownArticle(extractRawCodeText(doc.body), meta, 'native_document');
      if (built) return built;
    }
  }

  // 2. Embedded `<script type="text/markdown">` source
  const mdScript = doc.querySelector('script[type="text/markdown"], script[type="text/x-markdown"]');
  if (mdScript && acceptsEmbeddedSource(mdScript) && mdScript.textContent) {
    const built = buildNativeMarkdownArticle(mdScript.textContent, meta, 'embedded_markdown');
    if (built) return built;
  }

  // 3. Explicit raw Markdown view containers (e.g. GitHub `.md` code-view textarea or data-markdown-source)
  if (isMdPath) {
    const rawTextarea = doc.querySelector<HTMLTextAreaElement>(
      'textarea#read-only-cursor-text-area, textarea[data-testid="read-only-cursor-text-area"]',
    );
    if (rawTextarea && !rawTextarea.form && acceptsEmbeddedSource(rawTextarea) && !isElementHidden(rawTextarea)) {
      // Only the published source. Never read an edited field's current value.
      const built = buildNativeMarkdownArticle(rawTextarea.defaultValue, meta, 'embedded_markdown');
      if (built) return built;
    }
  }

  const rawAttrEl = doc.querySelector('[data-testid="raw-markdown"], [data-markdown-source]');
  if (rawAttrEl && !hasHiddenOrSkippedAncestor(rawAttrEl)) {
    const rawVal = rawAttrEl.getAttribute('data-markdown-source') || extractRawCodeText(rawAttrEl);
    const built = buildNativeMarkdownArticle(rawVal, meta, 'embedded_markdown');
    if (built) return built;
  }

  return null;
}

function collectVisibleScopes(doc: Document): Array<Document | ShadowRoot> {
  const scopes: Array<Document | ShadowRoot> = [doc];
  const seen = new Set<ShadowRoot>();
  const scan = (scope: Document | ShadowRoot): void => {
    if (scopes.length >= 40) return;
    const allEls = scope.querySelectorAll('*');
    for (const el of Array.from(allEls)) {
      if (scopes.length >= 40) return;
      const sr = (el as HTMLElement).shadowRoot;
      if (!sr || seen.has(sr)) continue;
      if (hasHiddenOrSkippedAncestor(el)) continue;
      seen.add(sr);
      scopes.push(sr);
      scan(sr);
    }
  };
  scan(doc);
  return scopes;
}

function queryVisibleInScopes(
  scopes: Array<Document | ShadowRoot>,
  selector: string,
  maxNodes = 60,
): Element[] {
  const out: Element[] = [];
  const seen = new Set<Element>();
  for (const scope of scopes) {
    if (out.length >= maxNodes) break;
    try {
      for (const match of Array.from(scope.querySelectorAll(selector))) {
        if (!seen.has(match) && !hasHiddenOrSkippedAncestor(match)) {
          seen.add(match);
          out.push(match);
          if (out.length >= maxNodes) break;
        }
      }
    } catch {
      // Ignore unsupported selectors
    }
  }
  return out;
}

function dropNestedElements(nodes: Element[]): Element[] {
  if (nodes.length <= 1) return nodes;
  const set = new Set(nodes);
  return nodes.filter((el) => {
    let p = el.parentElement;
    while (p) {
      if (set.has(p)) return false;
      p = p.parentElement;
    }
    return true;
  });
}

function extractRenderedMarkdownContainer(
  doc: Document,
  scopes: Array<Document | ShadowRoot>,
  baseUrl: string,
  meta: PageMeta,
): ExtractedArticle | null {
  // Multi-comment issue/PR threads should go through Defuddle / multi-node thread extraction
  const isMultiCommentThread =
    doc.querySelectorAll('[data-testid="issue-body-viewer"], .comment-body').length > 1;
  if (isMultiCommentThread) return null;

  for (const sel of RENDERED_MARKDOWN_SELECTORS) {
    const nodes = dropNestedElements(queryVisibleInScopes(scopes, sel, 4));
    if (nodes.length === 0) continue;
    if (sel === '.markdown-body' && nodes.length > 1) continue;
    const md = extractCleanMarkdownFromRoot(nodes[0], { stripBoilerplate: true, baseUrl });
    const extracted = articleBody(md, 'dom');
    const safe = extracted.markdown;
    if (safe.length >= 80 && !looksLikeCodeOrScriptLeak(safe)) {
      const h1Title = firstMarkdownHeading(safe);
      return {
        ...articleMeta(h1Title || meta.title, meta.author, meta.site),
        ...extracted,
        summary: redactInlineSecrets(meta.description || summarize(safe)).slice(0, 280),
        format: 'markdown',
        extractor: 'dom_markdown',
      };
    }
  }
  return null;
}

function extractPageMeta(doc: Document, url: string): PageMeta {
  const metaContent = (selectors: string[]): string => {
    for (const sel of selectors) {
      const val = doc.head?.querySelector(sel)?.getAttribute('content')?.trim();
      if (val) return val;
    }
    return '';
  };
  const heading = Array.from(doc.querySelectorAll('h1')).find((el) => !hasHiddenOrSkippedAncestor(el));
  const h1 = heading ? extractRawCodeText(heading).replace(/\s+/g, ' ').trim() : '';
  const ogTitle = metaContent(['meta[property="og:title"]', 'meta[name="twitter:title"]']);
  const docTitle = (doc.title || '').trim();
  const title = ogTitle && ogTitle.length >= 4 ? ogTitle : docTitle || h1 || url;
  const description = metaContent([
    'meta[property="og:description"]',
    'meta[name="description"]',
    'meta[name="twitter:description"]',
  ]);
  const author = metaContent(['meta[name="author"]', 'meta[property="article:author"]']) || undefined;
  const site = metaContent(['meta[property="og:site_name"]']) || undefined;
  return { ...articleMeta(title, author, site), description };
}

function extractJsonLdArticle(doc: Document): JsonLdArticle | null {
  const scripts = Array.from(doc.querySelectorAll('script[type="application/ld+json"]')).slice(0, 8);
  const candidates: Record<string, unknown>[] = [];
  const collect = (node: unknown): void => {
    if (!node || typeof node !== 'object') return;
    if (Array.isArray(node)) {
      for (const item of node) collect(item);
      return;
    }
    const rec = node as Record<string, unknown>;
    candidates.push(rec);
    if (Array.isArray(rec['@graph'])) {
      for (const g of rec['@graph']) collect(g);
    }
  };
  for (const s of scripts) {
    if (!acceptsEmbeddedSource(s)) continue;
    const raw = (s.textContent || '').trim();
    if (!raw || raw.length > 500_000) continue;
    try {
      collect(JSON.parse(raw));
    } catch {
      // Malformed JSON-LD
    }
  }
  let best: JsonLdArticle | null = null;
  let bestLen = 0;
  for (const c of candidates) {
    const rawBody =
      (typeof c.articleBody === 'string' && c.articleBody) ||
      (typeof c.text === 'string' && c.text) ||
      '';
    const body = rawBody.replace(/\s+/g, ' ').trim();
    if (body.length > bestLen) {
      bestLen = body.length;
      const authorObj = c.author;
      let author: string | undefined;
      if (typeof authorObj === 'string') author = authorObj.trim() || undefined;
      else if (authorObj && typeof authorObj === 'object' && !Array.isArray(authorObj)) {
        const n = (authorObj as Record<string, unknown>).name;
        if (typeof n === 'string' && n.trim()) author = n.trim();
      }
      const pub = c.publisher;
      let site: string | undefined;
      if (pub && typeof pub === 'object' && !Array.isArray(pub)) {
        const n = (pub as Record<string, unknown>).name;
        if (typeof n === 'string' && n.trim()) site = n.trim();
      }
      best = {
        title: typeof c.headline === 'string' ? c.headline.trim() : undefined,
        body,
        description: typeof c.description === 'string' ? c.description.trim() : undefined,
        author,
        site,
      };
    }
  }
  return best && bestLen >= 60 ? best : null;
}

export function extractFromSpaContainers(doc: Document, baseUrl: string): SpaCandidate {
  const scopes = collectVisibleScopes(doc);
  let bestSpecific = '';

  // 1. Multi-node threads/conversations (deduplicating nested elements)
  for (const sel of MULTI_NODE_SELECTORS) {
    const nodes = dropNestedElements(queryVisibleInScopes(scopes, sel, 60));
    if (!nodes.length) continue;
    const chunks: string[] = [];
    for (const node of nodes) {
      const role = node.getAttribute('data-message-author-role');
      const md = extractCleanMarkdownFromRoot(node, { stripBoilerplate: true, baseUrl });
      if (!md || md.length < 4) continue;
      chunks.push(role ? `**${role}**: ${md}` : md);
    }
    if (!chunks.length) continue;
    const joined = normalizeMarkdown(chunks.join('\n\n'));
    if (!looksLikeCodeOrScriptLeak(joined) && joined.length > bestSpecific.length) {
      bestSpecific = joined;
    }
  }

  // 2. High-precision editorial/article containers
  for (const sel of SPECIFIC_ARTICLE_SELECTORS) {
    const nodes = queryVisibleInScopes(scopes, sel, 10);
    for (const node of nodes) {
      const md = extractCleanMarkdownFromRoot(node, { stripBoilerplate: true, baseUrl });
      if (md.length < 40 || looksLikeCodeOrScriptLeak(md)) continue;
      if (md.length > bestSpecific.length) {
        bestSpecific = md;
      }
    }
  }

  if (bestSpecific.length >= 150) {
    return { markdown: bestSpecific, specific: true };
  }

  // 3. Broader layout fallbacks only if specific article selectors were sparse
  let bestGeneric = '';
  for (const sel of GENERIC_MAIN_SELECTORS) {
    const nodes = queryVisibleInScopes(scopes, sel, 6);
    for (const node of nodes) {
      const md = extractCleanMarkdownFromRoot(node, { stripBoilerplate: true, baseUrl });
      if (md.length < 40 || looksLikeCodeOrScriptLeak(md)) continue;
      if (md.length > bestGeneric.length) {
        bestGeneric = md;
      }
    }
  }

  if (bestSpecific.length >= 40 && bestSpecific.length >= bestGeneric.length * 0.6) {
    return { markdown: bestSpecific, specific: true };
  }
  return { markdown: bestGeneric || bestSpecific, specific: Boolean(bestSpecific && !bestGeneric) };
}

export function cloneSanitizedDocument(doc: Document, shadowExamples?: Map<Element, Element[]>): Document {
  const clone = doc.cloneNode(true) as Document;
  // Readers rewrite DOM attributes and lose stylesheet/slot context. Remove
  // excluded subtrees before either reader can promote them into an article.
  // Metadata scripts have their own explicit extraction paths below.
  const originals = doc.querySelectorAll('*');
  const copies = clone.querySelectorAll('*');
  if (originals.length !== copies.length) throw new Error('Inconsistent document clone');
  for (let i = 0; i < originals.length; i++) {
    const node = originals[i];
    const copy = copies[i];
    if (!copy.isConnected || node === doc.documentElement || node === doc.head) continue;
    if (node.localName === 'script') {
      copy.remove();
      continue;
    }
    if (doc.head?.contains(node)) continue;
    const checkbox = node.localName === 'input' && node.getAttribute('type')?.toLowerCase() === 'checkbox';
    if ((!checkbox && SKIP_TAGS.has(node.localName)) || isElementHidden(node)) {
      copy.remove();
    } else if (node.shadowRoot) {
      // Never copy unassigned light children, shadow markup or toolbar controls.
      // Only the structured path supplies checked, read-only examples.
      const fragment = clone.createDocumentFragment();
      for (const sample of shadowExamples?.get(node) ?? []) {
        const text = extractRawCodeText(sample);
        if (!text.trim()) continue;
        const pre = clone.createElement('pre');
        const code = clone.createElement('code');
        const lang = detectCodeLanguage(sample);
        if (lang) code.className = 'language-' + lang;
        code.textContent = text;
        pre.append(code);
        fragment.append(pre);
      }
      copy.replaceWith(fragment);
    } else if (checkbox) {
      // Preserve static task-list markup without values or runtime checkbox state.
      const marker = clone.createElement('input');
      marker.type = 'checkbox';
      marker.defaultChecked = node.hasAttribute('checked');
      copy.replaceWith(marker);
    }
  }

  // Preserve semantics that Defuddle/Readability attribute sanitizers otherwise strip:
  // 1. Inline-styled tracking pixels / tiny decorative icons -> strip before `style` is dropped
  for (const img of Array.from(clone.querySelectorAll('img'))) {
    const w = parsePxDimension(img, 'width');
    const h = parsePxDimension(img, 'height');
    if ((w !== null && w <= 3) || (h !== null && h <= 3) || (w !== null && h !== null && w <= 24 && h <= 24)) {
      img.remove();
    }
  }
  // 2. Table cell `style="text-align: ..."` -> standard `align` attribute preserved by Defuddle
  for (const cell of Array.from(clone.querySelectorAll('th[style], td[style]'))) {
    if (!cell.hasAttribute('align')) {
      const al = cellAlignment(cell);
      if (al) cell.setAttribute('align', al);
    }
  }
  // 3. Code block wrapper languages (`highlight-source-*`, `data-language`, `lang-*`) -> `data-lang`
  for (const pre of Array.from(clone.querySelectorAll('pre'))) {
    const lang = detectCodeLanguage(pre);
    if (lang) {
      if (!pre.hasAttribute('data-lang')) pre.setAttribute('data-lang', lang);
      const code = pre.querySelector('code');
      if (code && !code.hasAttribute('data-lang')) {
        code.setAttribute('data-lang', lang);
      }
    }
  }

  return clone;
}

const markdownExtensions = [gfmToMarkdown({ tablePipeAlign: false })];

// Only enter on structured documents at capture time. Reuse the bounded
// visible-scope scan, including components that moved examples at hydration.
function structuredArticle(
  doc: Document, scopes: Array<Document | ShadowRoot>, baseUrl: string, meta: PageMeta,
): ExtractedArticle | null {
  const scopeSelector = 'main, [role="main"], #main, article, [itemprop="articleBody"]';
  if (!doc.querySelector(scopeSelector) || doc.querySelector(MULTI_NODE_SELECTORS.join(','))) return null;
  const examples = new Map<Element, Element[]>();
  for (const pre of queryVisibleInScopes(scopes.slice(1), 'pre')) {
    const host = (pre.getRootNode() as ShadowRoot).host;
    if (!host?.closest(scopeSelector) || pre.parentElement?.closest('pre')) continue;
    const blocks = examples.get(host) ?? [];
    blocks.push(pre);
    examples.set(host, blocks);
  }
  if (!examples.size && !doc.querySelector('pre, table')) return null;

  const copy = cloneSanitizedDocument(doc, examples);
  const boilerplate = 'nav, aside, footer, [role="navigation"], [role="contentinfo"], .article-footer, .post-footer, .prevnext';
  for (const el of copy.querySelectorAll(boilerplate)) el.remove();
  const articles = copy.querySelectorAll('article');
  if (articles.length > 1) return null;
  const scope = articles[0] ?? copy.querySelector(scopeSelector);
  if (!scope || !scope.querySelector('pre, table')) return null;

  // Readability mutates its input. Keep the filtered original, never restore text
  // from the live page (even a code sample can contain hidden or editable nodes).
  // Collapse syntax-highlighting spans only after filtering. Some highlighters
  // wrap every line in a div without a newline; preserve empty lines and indents.
  for (const pre of scope.querySelectorAll('pre')) {
    const wrapper = pre.childNodes.length === 1 && pre.firstElementChild?.localName === 'code'
      ? pre.firstElementChild : pre;
    const lines = Array.from(wrapper.children);
    let text: string;
    if (lines.length && lines.every(line => line.localName === 'div') &&
        !pre.querySelector('br') && Array.from(wrapper.childNodes).every(
          n => n.nodeType !== Node.TEXT_NODE || !n.textContent?.trim())) {
      text = lines.map(line => line.textContent).join('\n');
    } else if (pre.querySelector('span') && !pre.querySelector(':not(span, code)')) {
      text = pre.textContent ?? '';
    } else continue;
    const code = copy.createElement('code');
    code.textContent = text;
    pre.replaceChildren(code);
  }

  // Normalize destinations before Readability resolves them against the clone's URL.
  for (const a of copy.querySelectorAll('a[href]')) {
    const href = resolveSafeUrl(a.getAttribute('href'), baseUrl);
    a.removeAttribute('title');
    if (href) a.setAttribute('href', href);
    else a.replaceWith(...a.childNodes);
  }
  const allowedImages = new Set<string>();
  for (const img of copy.querySelectorAll('img')) {
    const href = safeImageSource(img, baseUrl);
    if (!href) img.remove();
    else {
      // Do not let the reader promote unrelated data-* attributes into URLs.
      const clean = copy.createElement('img');
      clean.setAttribute('src', href);
      clean.setAttribute('alt', (img.getAttribute('alt') ?? '').trim().slice(0, 200));
      allowedImages.add(href);
      img.replaceWith(clean);
    }
  }

  // Preserve task markers, table alignment and ordered list starts. Reader
  // cleanup discards these attributes, so render the filtered scope directly.
  const rich = scope.querySelector('input[type=checkbox], ol[start], th[align], td[align]');
  const reader = rich ? null : new Readability(copy.cloneNode(true) as Document, {
    serializer: node => node as Element,
  }).parse();
  const parsed = reader?.content;
  const before = scope.querySelectorAll('pre');
  let root: Element = scope;
  if (parsed) {
    const after = parsed.querySelectorAll('pre');
    if (before.length === after.length &&
        scope.querySelectorAll('table').length === parsed.querySelectorAll('table').length &&
        Array.from(before).every((pre, i) => pre.textContent === after[i].textContent)) {
      root = parsed;
    }
  }

  // Reader cleanup can synthesize an image out of figure/picture attributes.
  if (root === parsed) {
    for (const img of root.querySelectorAll('img')) {
      if (!img.getAttribute('alt') || !allowedImages.has(img.getAttribute('src') ?? '')) img.remove();
    }
  }

  let markdown: string;
  if (rich) {
    markdown = extractCleanMarkdownFromRoot(scope, { stripBoilerplate: true, baseUrl });
  } else {
    root.querySelectorAll('pre').forEach((pre, index) => {
      const lang = detectCodeLanguage(before[index]);
      if (lang) pre.querySelector('code')?.classList.add('language-' + lang);
    });
    const tree = toMdast(fromDom(root), { nodeHandlers: { comment: () => undefined } });
    markdown = toMarkdown(tree, { extensions: markdownExtensions });
  }
  const body = articleBody(markdown, 'dom');
  if (body.markdown.length < 40 || looksLikeCodeOrScriptLeak(body.markdown)) return null;
  return {
    ...articleMeta(reader?.title || meta.title, reader?.byline || meta.author, reader?.siteName || meta.site),
    ...body,
    summary: redactInlineSecrets(meta.description || summarize(body.markdown)).slice(0, 280),
    format: 'markdown',
    extractor: rich ? 'dom_markdown' : root === parsed ? 'readability_gfm' : 'dom_gfm',
  };
}

export function extractPageArticle(doc: Document, url: string): ExtractedArticle {
  if (!doc.body || isExcludedContentNode(doc.body)) return emptyArticle();
  const meta = extractPageMeta(doc, url);
  const fallbackTitle = meta.title;
  const baseUrl = resolveDocumentBaseUrl(doc, url);

  // 0. Synchronous Native Markdown detection (direct text/markdown, raw .md <pre>, raw textarea/script)
  const syncNative = extractSyncNativeMarkdown(doc, url, meta);
  if (syncNative) {
    return syncNative;
  }

  // 0.5 Single-document rendered Markdown views (GitHub/GitLab/Wiki/Docs `.markdown-body`)
  const scopes = collectVisibleScopes(doc);
  const renderedMd = extractRenderedMarkdownContainer(doc, scopes, baseUrl, meta);
  if (renderedMd) {
    return renderedMd;
  }

  try {
    const structured = structuredArticle(doc, scopes, baseUrl, meta);
    if (structured) return structured;
  } catch {
    // Malformed or unsupported markup still has the original, filtered fallbacks.
  }

  // Pre-compute live-DOM SPA/Shadow-DOM candidate before cloneNode(true) loses ShadowRoots
  const spaCand = extractFromSpaContainers(doc, baseUrl);
  const spaBody = articleBody(spaCand.markdown, 'dom');
  const spaSafe = spaBody.markdown;

  // 1. Primary: Defuddle
  try {
    const clone = cloneSanitizedDocument(doc);
    const defuddle = new Defuddle(clone, { url, markdown: true } as Record<string, unknown>);
    const res = defuddle.parse() as {
      title?: string;
      content?: string;
      description?: string;
      author?: string;
      site?: string;
    };
    if (res && typeof res.content === 'string' && res.content.trim().length >= 80) {
      const looksLikeHtmlFragment = /<(?:article|div|p|section|main|h[1-6]|ul|ol|li|table|pre|blockquote|span|a|img|strong|em)\b/i.test(
        res.content.replace(/```[\s\S]*?```/g, ''),
      );
      const cleaned = looksLikeHtmlFragment
        ? htmlToCleanMarkdown(res.content, baseUrl, doc)
        : normalizeMarkdown(res.content);
      const extracted = articleBody(cleaned, 'dom');
      const safe = extracted.markdown;
      const severelyTruncated = spaCand.specific && spaSafe.length >= 400 && safe.length < spaSafe.length * 0.35;
      if (safe.length >= 80 && !looksLikeCodeOrScriptLeak(safe) && !severelyTruncated) {
        return {
          ...articleMeta(res.title || fallbackTitle, res.author || meta.author, res.site || meta.site),
          ...extracted,
          summary: redactInlineSecrets(res.description || meta.description || summarize(safe)).slice(0, 280),
          format: 'markdown',
          extractor: 'defuddle',
        };
      }
    }
  } catch {
    // Fall through to Readability
  }

  // 2. Fallback: Mozilla Readability
  try {
    const clone = cloneSanitizedDocument(doc);
    const article = new Readability(clone).parse();
    if (article && article.content && article.content.trim().length >= 60) {
      const extracted = articleBody(htmlToCleanMarkdown(article.content, baseUrl, doc), 'dom');
      const md = extracted.markdown;
      const severelyTruncated = spaCand.specific && spaSafe.length >= 400 && md.length < spaSafe.length * 0.35;
      if (md.length >= 40 && !looksLikeCodeOrScriptLeak(md) && !severelyTruncated) {
        return {
          ...articleMeta(article.title || fallbackTitle, article.byline || meta.author, article.siteName || meta.site),
          ...extracted,
          summary: redactInlineSecrets(article.excerpt || meta.description || summarize(md)).slice(0, 280),
          format: 'markdown',
          extractor: 'readability',
        };
      }
    }
  } catch {
    // Fall through to structured SPA / Shadow DOM extractor
  }

  // 3. Structured SPA & Shadow-DOM container extractor
  if (spaSafe.length >= 40) {
    return {
      title: fallbackTitle,
      ...spaBody,
      summary: redactInlineSecrets(meta.description || summarize(spaSafe)).slice(0, 280),
      author: meta.author,
      site: meta.site,
      format: 'markdown',
      extractor: 'spa_container',
    };
  }

  // 4. Structured JSON-LD articleBody fallback (SSR news/blog/paywall schemas)
  const ld = extractJsonLdArticle(doc);
  if (ld && ld.body && ld.body.length >= 60) {
    const extracted = articleBody(ld.body, 'json_ld');
    return {
      ...articleMeta(ld.title || fallbackTitle, ld.author || meta.author, ld.site || meta.site),
      ...extracted,
      summary: redactInlineSecrets(ld.description || meta.description || summarize(extracted.markdown)).slice(0, 280),
      format: 'markdown',
      extractor: 'json_ld',
    };
  }

  // 5. Final fallback: cleaned visible DOM Markdown (NEVER raw textContent with scripts/styles!)
  let cleanedBody = extractCleanMarkdownFromRoot(doc.body, { stripBoilerplate: true, baseUrl });
  if (cleanedBody.length < 40 && doc.body) {
    cleanedBody = extractCleanMarkdownFromRoot(doc.body, { stripBoilerplate: false, baseUrl });
  }
  // Never mix publisher descriptions with a short visible shell and present
  // them together as observed body text.
  const extracted = cleanedBody.length < 40 && meta.description.length >= 40
    ? articleBody(meta.description, 'metadata')
    : articleBody(cleanedBody, 'dom');
  return {
    title: fallbackTitle,
    ...extracted,
    summary: redactInlineSecrets(meta.description || summarize(extracted.markdown)).slice(0, 280),
    author: meta.author,
    site: meta.site,
    format: 'markdown',
    extractor: 'dom_markdown',
  };
}

function emptyArticle(): ExtractedArticle {
  return { ...articleBody('', 'empty'), title: '', summary: '', format: 'markdown', extractor: 'dom_fallback' };
}

/** Bound the decoded alternate while reading it, even without Content-Length. */
async function readAlternate(resp: Response): Promise<string> {
  if (!resp.body) return '';
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let text = '';
  try {
    while (text.length <= MAX_ALTERNATE_FETCH_CHARS) {
      const { value, done } = await reader.read();
      if (done) {
        text += decoder.decode();
        return text.length <= MAX_ALTERNATE_FETCH_CHARS ? text : '';
      }
      text += decoder.decode(value, { stream: true });
    }
    await reader.cancel();
    return '';
  } finally {
    reader.releaseLock();
  }
}

export async function extractPageArticleAsync(
  doc: Document,
  url: string,
  opts: {
    fetchFn?: typeof fetch;
    blockedDomains?: string[];
    timeoutMs?: number;
  } = {},
): Promise<ExtractedArticle> {
  if (!doc.body || isExcludedContentNode(doc.body)) return emptyArticle();
  const startUrl = doc.URL;
  const meta = extractPageMeta(doc, url);

  // 1. Synchronous native Markdown in DOM (zero network)
  const syncNative = extractSyncNativeMarkdown(doc, url, meta);
  if (syncNative) {
    return syncNative;
  }

  // 2. Strictly same-origin `<link rel="alternate" type="text/markdown">` zero-cookie fetch
  const fetchFn = opts.fetchFn || (typeof fetch === 'function' ? fetch : undefined);
  if (fetchFn) {
    const altUrls = findSameOriginMarkdownAlternates(doc, url, opts.blockedDomains || []);
    const timeoutMs = Math.max(500, Math.min(opts.timeoutMs ?? DEFAULT_ALTERNATE_TIMEOUT_MS, 5_000));
    for (const altUrl of altUrls.slice(0, 2)) {
      if (doc.URL !== startUrl) return emptyArticle();
      const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
      const timer = controller ? setTimeout(() => controller.abort(), timeoutMs) : null;
      try {
        const resp = await fetchFn(altUrl, {
          method: 'GET',
          credentials: 'omit',
          referrerPolicy: 'no-referrer',
          mode: 'same-origin',
          redirect: 'error',
          headers: { Accept: 'text/markdown, text/x-markdown;q=0.9' },
          ...(controller ? { signal: controller.signal } : {}),
        });
        if (!resp.ok || resp.redirected || (resp.url && resp.url !== altUrl)) continue;
        const ctype = (resp.headers?.get?.('content-type') || '').split(';', 1)[0].trim().toLowerCase();
        if (!MARKDOWN_MEDIA_TYPES.has(ctype)) continue;
        const rawText = await readAlternate(resp);
        if (!rawText || controller?.signal.aborted) continue;
        if (doc.URL !== startUrl || isExcludedContentNode(doc.body)) return emptyArticle();
        if (!findSameOriginMarkdownAlternates(doc, url, opts.blockedDomains).includes(altUrl)) continue;
        const built = buildNativeMarkdownArticle(rawText, extractPageMeta(doc, url), 'alternate_markdown', altUrl);
        if (built) return built;
      } catch {
        // Cleanly fall through to next alternate or HTML->MD extraction
      } finally {
        if (timer !== null) clearTimeout(timer);
      }
    }
  }

  // 3. Full-fidelity DOM / Defuddle / Readability / SPA / JSON-LD extraction
  if (doc.URL !== startUrl) return emptyArticle();
  return extractPageArticle(doc, url);
}
