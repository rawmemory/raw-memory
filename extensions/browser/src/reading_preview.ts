import { isExcludedContentNode, type ExtractedArticle } from './extractor';
import { eligibleObjectUrl } from './object_policy';
import { readingLength } from './reading';
import { redactInlineSecrets } from './sanitizer';

const LIMIT = 2048;
const SKIP = 'nav,aside,footer,[role=navigation],[role=button],[role=menu],[role=dialog],[role=feed],' +
  '[role=comment],.comment-item,[data-private],[data-sensitive],[role=log],.private,.chat,.messages,.inbox,.conversation';
const BLOCK = /^(?:br|p|li|div|section|h[1-6]|pre|tr|blockquote|figcaption)$/;

// Sample a single explicit reading region. No whole-page fallback, reader
// library, DOM clone, URL fetch, or long-lived reference to the page.
export function readingPreview(doc: Document, url: string): ExtractedArticle | undefined {
  if (!eligibleObjectUrl(url)) return;
  const main = doc.querySelector('main,[role=main],#main');
  const scope = main ?? doc;
  if (scope.getElementsByTagName('article').item(1)) return;
  const articles = scope.querySelectorAll('article,[role=article]');
  if (articles.length > 1) return;
  const root = articles[0] ?? scope.querySelector('[itemprop=articleBody]') ?? main;
  if (!root || root.shadowRoot || root.closest(SKIP) || isExcludedContentNode(root)) return;

  const until = performance.now() + 5;
  let count = 0, raw = '';
  let node: Node | null = root.firstChild;
  // Preserve adjoining inline runs for redaction. Read a little beyond
  // the output cap so secrets at its edge can be filtered before slicing.
  while (node && raw.length < LIMIT + 256 && ++count <= 256) {
    if (count % 8 === 0 && performance.now() >= until) break;
    if (node.nodeType === Node.TEXT_NODE) {
      raw += (node as Text).substringData(0, LIMIT + 256 - raw.length);
    } else if (node instanceof Element && !node.shadowRoot && !node.matches(SKIP) && !isExcludedContentNode(node)) {
      if (BLOCK.test(node.localName)) raw += ' ';
      if (node.firstChild) {
        node = node.firstChild;
        continue;
      }
    }
    while (node && node !== root && !node.nextSibling) {
      node = node.parentNode;
      if (node instanceof Element && BLOCK.test(node.localName)) raw += ' ';
    }
    if (!node || node === root) break;
    node = node.nextSibling;
  }

  const title = redactInlineSecrets(doc.title.slice(0, 512)).trim().slice(0, 220).replace(/[\uD800-\uDBFF]$/, '');
  const text = redactInlineSecrets(raw.replace(/\s+/g, ' ')).trim().slice(0, LIMIT).replace(/[\uD800-\uDBFF]$/, '');
  if (text.length < 40 || text === title || /^https?:\/\/\S+$/i.test(text)) return;
  const size = readingLength(text);
  return {
    title, markdown: text, summary: '', format: 'plain_text', contentSource: 'dom', extractor: 'dom_fallback',
    wordCount: size.han_chars + size.latin_words, truncated: true, originalChars: text.length,
  };
}
