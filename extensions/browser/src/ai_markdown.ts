/** A turn is a small document, not a whole page. Reuse the article Markdown
 * writer on an inert allowlisted tree. Never copy source HTML or fetch media. */
import { extractCleanMarkdownFromRoot, isExcludedContentNode } from './extractor';
import { redactInlineSecrets, sanitizeArticleUrl } from './sanitizer';
import { TurnPreviews, type ImagePreview } from './ai_rich';

export const AI_TURN_LIMIT = 60_000;

// Avoid leaving a broken surrogate at the wire limit.
export function limitText(text: string, limit: number): string {
  return text.slice(0, limit).replace(/[\uD800-\uDBFF]$/u, '');
}

const SAFE_TAGS = new Set((
  'a b blockquote br code del div em h1 h2 h3 h4 h5 h6 hr i li ol p pre s span strong ' +
  'table tbody td th thead tr ul'
).split(' '));

// Cached content can also be mounted inside a visible message.
const INACTIVE = '[data-transcript-hidden="true"], [data-surface-pane-active="false"], ' +
  '[data-session-switch-state]:not([data-session-switch-state="ready"])';

// Do not take unpublished edits, other conversations in navigation, tool
// payloads, model reasoning panels, or extension UI as authored messages.
const EXCLUDE = [
  INACTIVE,
  'aside', 'nav', 'footer', 'form', 'button', 'dialog', 'menu', 'input', 'select', 'textarea',
  'option', 'script', 'style', 'template', 'noscript', 'svg', 'iframe', 'object', 'embed',
  '[role="navigation"]', '[role="toolbar"]', '[role="menu"]', '[role="dialog"]', '[role="tooltip"]', '[role="button"]',
  '[role="textbox"]', '[role="searchbox"]', '[role="combobox"]', '[role="spinbutton"]',
  '[data-slate-editor]', '[data-lexical-editor]', '[data-private]', '[data-sensitive]',
  '[data-testid="composer"]', '[data-testid="message-actions"]', '[data-testid="thinking"]',
  '[data-message-author-role="tool"]', '[data-message-author-role="system"]', '[data-role="tool"]',
  '[data-role="system"]', '[data-message-role="tool"]', '[data-message-role="system"]',
  '[data-testid="sidebar"]', '[data-testid="composer-input"]',
  '.sr-only', '.visually-hidden', '.cdk-visually-hidden', '.screen-reader-user-query-label',
  '.screen-reader-model-response-label', '.ds-think-content', 'model-thoughts', 'thinking-panel',
  '.qwen-chat-thinking-tool-status-card-wraper', '.qwen-chat-tool-status-card',
  '[class*="thinkingContent-"]', '.recommend-query-wrap', '[data-answer-feedback-toolbar]',
  '.chat-content-item .segment-avatar', '.chat-content-item .segment-user-action-row',
  '.chat-content-item .segment-assistant-actions', '.chat-content-item .process-flow__header',
  '.chat-content-item .process-flow__entry:not(.is-body-text)', '.chat-content-item .segment-code-header',
  '.chat-content-item .stop-tip-wrapper', '.chat-content-item .segment-generate-tip',
  '.chat-content-item .thinking', '.chat-content-item .suggestions',
  '.chat-content-item .rag-tag', '.qk-markdown [class*="options-item-"]',
  '.user-message-footer', '.response-message-footer',
  '.agent-chat__conv--human__toolbar', '.agent-chat__conv--ai__toolbar', '.agent-chat__toolbar',
  '.hyc-component-reasoner__think', '.hyc-card-box-process-list', '.hyc-common-markdown__code__hd',
  '.hyc-content-option', '.hyc-card-box-card-list',
].join(',');

export function excludedMessage(el: Element): boolean {
  return Boolean(el.closest(EXCLUDE)) || isExcludedContentNode(el);
}

const ATTACHMENT = [
  '.chat-content-item .attachment-list-file', 'img', 'video', 'audio', 'canvas', '[data-attachment-id]', '[data-file-id]',
  '[data-testid="attachment"]', '[data-testid="file-card"]', '[data-testid="file-card-stack"]',
  '[data-testid="image-attachment"]', 'file-attachment', 'uploaded-file', 'a[download]',
].join(',');

// The root was checked with all its ancestors. Visit descendants top down,
// checking each against the original live CSS before copying its children.
function hidden(el: Element, renderedQueryLine = false): boolean {
  if (el.matches('[hidden],[inert],details:not([open])')) return true;
  if (!renderedQueryLine && el.matches('[aria-hidden="true" i]')) return true;
  const editing = el.getAttribute('contenteditable');
  if (editing !== null && editing.trim().toLowerCase() !== 'false') return true;
  try {
    const style = el.ownerDocument.defaultView?.getComputedStyle(el) ?? (el as HTMLElement).style;
    return style?.display === 'none' || style?.visibility === 'hidden' || style?.visibility === 'collapse'
      || style?.contentVisibility === 'hidden' || style?.opacity === '0';
  } catch {
    // Some DOM implementations have no computed style for MathML.
    return el.namespaceURI !== 'http://www.w3.org/1998/Math/MathML' || el.hasAttribute('style');
  }
}

function formulaSource(el: Element): string | null {
  const annotation = el.querySelector('annotation[encoding="application/x-tex"]');
  if (!annotation || annotation.childElementCount || annotation.closest(EXCLUDE)) return null;
  for (let cur: Element | null = annotation; cur && cur !== el; cur = cur.parentElement) {
    if (hidden(cur)) return null;
  }
  return annotation.textContent;
}

// Stop controls may belong to a form. Only check visibility, never read it.
export function hasVisibleStatus(root: ParentNode, selector: string): boolean {
  for (const status of root.querySelectorAll(selector)) {
    if (status.closest(INACTIVE)) continue;
    let el: Element | null = status;
    while (el && !hidden(el)) el = el.parentElement;
    if (!el) return true;
  }
  return false;
}

export interface TurnBody {
  text: string;
  truncated?: boolean;
  attachments?: number;
  images?: ImagePreview[];
}

/** Extract rendered message content only. Keep line breaks in plain prompts,
 * code fences and tables. Explicitly report media we could not retain. */
export function turnBody(
  root: Element, baseUrl: string, geminiPrompt = false, images = false, blockedDomains: string[] = [],
): TurnBody {
  if (excludedMessage(root)) return { text: '' };
  const doc = root.ownerDocument.implementation.createHTMLDocument('');
  const previews = images ? new TurnPreviews(blockedDomains) : null;
  let attachments = 0;
  let chars = 0;
  let nodes = 0;
  let truncated = false;
  // Limit work even on enormous highlighted code blocks and deeply nested input.
  function copy(node: Node, target: Element, depth: number, preserve: boolean, mediaOnly = false): void {
    if (truncated) return;
    if (++nodes > 30_000 || depth > 96 || chars > AI_TURN_LIMIT * 2) {
      truncated = true;
      return;
    }
    if (node.nodeType === Node.TEXT_NODE) {
      let text = node.nodeValue || '';
      if (chars + text.length > AI_TURN_LIMIT * 2) {
        text = limitText(text, AI_TURN_LIMIT * 2 - chars);
        truncated = true;
      }
      chars += text.length;
      if (!preserve || !text.includes('\n')) {
        target.append(text);
      } else {
        for (const [i, line] of text.split(/\r?\n/).entries()) {
          if (++nodes > 30_000) {
            truncated = true;
            break;
          }
          if (i) target.append(doc.createElement('br'));
          target.append(line);
        }
      }
      return;
    }
    if (node.nodeType !== Node.ELEMENT_NODE) return;
    const el = node as Element;
    // Gemini gives the reader a separate, prefixed heading. Its rendered
    // prompt lines are excluded from the accessibility tree to avoid echoes.
    const renderedQueryLine = geminiPrompt
      && el.matches('user-query-content .query-text > p.query-text-line')
      && !!el.parentElement?.querySelector(':scope > .screen-reader-user-query-label');
    if (el.matches(EXCLUDE) || hidden(el, renderedQueryLine)) return;
    // The carousel inserts display titles asynchronously beside its images.
    // Keep the media and authored prose, not this volatile gallery chrome.
    if (el.matches('[class*="caption-title-"]') && el.parentElement?.matches('[class*="caption-"]') &&
        el.closest('[data-testid="receive_message"]') && el.parentElement.parentElement?.querySelector('img')) return;
    // Shared link titles are third-party quotes. Do not attribute the app
    // name, icon, or preview to the prompt, or lose a link-only message.
    if (!mediaOnly && el.matches('.agent-chat__conv--human .hyc-link-card')) {
      const card = doc.createElement('blockquote');
      card.append('[分享链接]');
      target.append(card);
      attachments++;
      const title = el.querySelector('.hyc-link-card__right__title');
      if (title && !excludedMessage(title)) copy(title, card, depth + 1, false);
      return;
    }
    // Some code cards place controls and a generated diagram in an outer
    // pre. Extract the visible source once, retaining indentation and language.
    if (!mediaOnly && el.matches('pre.ybc-pre-component')) {
      const sources = el.querySelectorAll('code');
      if (sources.length === 1 && !excludedMessage(sources[0])) {
        const block = doc.createElement('pre');
        target.append(block);
        copy(sources[0], block, depth + 1, false);
        return;
      }
    }
    if (previews && el instanceof HTMLImageElement) {
      const marker = previews.placeholder(el);
      if (marker) {
        target.append(marker);
        chars += marker.length;
        attachments++;
      }
      return;
    }
    // A file wrapper may contain a photo as well as private file names and
    // controls. Only look for visible images, never copy other card content.
    if (mediaOnly || (previews && el.matches('[data-testid="image-attachment"],[data-attachment-id],[data-testid="attachment"]'))) {
      const before = attachments;
      for (const child of el.children) {
        if (truncated) break;
        copy(child, target, depth + 1, false, true);
      }
      if (!mediaOnly && before === attachments) attachments++;
      return;
    }
    if (el.matches(ATTACHMENT)) {
      if (!el.matches('[role="presentation"],.avatar,[data-testid="avatar"]')) attachments++;
      return;
    }
    // Prefer the one semantic equation over duplicated visual and MathML renderings.
    if (el.matches('.katex,math,mjx-container,[data-math]')) {
      const tex = el.getAttribute('data-tex') || formulaSource(el);
      if (tex?.trim()) {
        const delim = el.closest('.katex-display,[display="block"]') ? '$$' : '$';
        target.append(delim + limitText(tex.trim(), AI_TURN_LIMIT) + delim);
        chars += tex.length;
        if (tex.length > AI_TURN_LIMIT) truncated = true;
        return;
      }
    }
    if (el.matches('annotation') || (el.localName === 'time' && el.parentElement === root
      && root.matches('article[data-message-author-role]'))) return;
    const tag = SAFE_TAGS.has(el.localName) ? el.localName : 'span';
    // The Markdown writer pads short rows. Bound the width of ragged tables.
    if ((tag === 'td' || tag === 'th') && target.childElementCount >= 128) {
      truncated = true;
      return;
    }
    const out = doc.createElement(tag);
    target.append(out);
    if (tag === 'a' && !(previews && el.querySelector('img'))) {
      const href = el.getAttribute('href');
      if (href && !href.startsWith('#')) {
        try {
          const url = new URL(href, baseUrl);
          if (['https:', 'http:'].includes(url.protocol)) {
            // Temporary signed links and account selectors are not evidence.
            url.search = url.hash = '';
            out.setAttribute('href', sanitizeArticleUrl(url));
          }
        } catch { /* preserve the rendered label only */ }
      }
    }
    if (tag === 'code' || tag === 'pre') {
      const lang = el.getAttribute('data-language') || el.getAttribute('data-lang')
        || el.className.match(/(?:^|\s)(?:language|lang)-([a-z0-9_+#.-]+)/i)?.[1];
      if (lang && /^[a-z0-9_+#.-]{1,32}$/i.test(lang)) out.setAttribute('data-language', lang);
    }
    if (tag === 'ol' && /^\d{1,6}$/.test(el.getAttribute('start') || '')) {
      out.setAttribute('start', el.getAttribute('start')!);
    }
    const preformatted = tag !== 'pre' && tag !== 'code' && (preserve
      || el.matches('.whitespace-pre-wrap,.user-content,.user-message-content,.query-text,.question-text-card')
      || (el === root && el.childElementCount === 0));
    for (const child of el.childNodes) {
      if (truncated) break;
      copy(child, out, depth + 1, preformatted);
    }
  }
  copy(root, doc.body, 0, false);
  const markdown = redactInlineSecrets(extractCleanMarkdownFromRoot(doc.body, { baseUrl }));
  const text = limitText(markdown, AI_TURN_LIMIT).trim();
  const cut = truncated || markdown.length > AI_TURN_LIMIT;
  const retained = cut ? undefined : previews?.retained(text);
  return {
    text,
    ...(retained?.length ? { images: retained } : {}),
    ...(attachments ? { attachments } : {}),
    ...(cut ? { truncated: true } : {}),
  };
}
