// This module is bundled only for the isolated lab. The MV3 entry points never import this module.
import { extract } from 'webxtract';
import TurndownService from 'turndown';
import { gfm } from 'turndown-plugin-gfm';
import { fromDom } from 'hast-util-from-dom';
import { toMdast } from 'hast-util-to-mdast';
import { toMarkdown } from 'mdast-util-to-markdown';
import { gfmToMarkdown } from 'mdast-util-gfm';
import { Readability } from '@mozilla/readability';
import {
  articleBody, cloneSanitizedDocument, extractFromSpaContainers, extractPageArticle,
  isExcludedContentNode,
} from '../src/extractor.ts';

const turndown = new TurndownService({ headingStyle: 'atx', codeBlockStyle: 'fenced' });
turndown.use(gfm);
const gfmExtensions = [gfmToMarkdown()];

function mainRoot(copy) {
  for (const el of copy.querySelectorAll('nav, aside, footer, [role="navigation"]')) el.remove();
  const articles = copy.querySelectorAll('article');
  if (articles.length === 1) return articles[0];
  return copy.querySelector('main, [role="main"]') ?? copy.body;
}

function domCandidate(doc, url) {
  return articleBody(extractFromSpaContainers(doc, url).markdown, 'dom');
}

async function webxtract(copy, url) {
  const html = copy.documentElement.outerHTML;
  const result = await extract(html, { formats: ['markdown'], url });
  // A document can contain useful code even if the article classifier rejects it.
  return { ...articleBody(result.markdown, 'dom'), isArticle: result.isArticle };
}

function unified(root) {
  const tree = toMdast(fromDom(root));
  return articleBody(toMarkdown(tree, { extensions: gfmExtensions }), 'dom');
}

function readRoot(copy) {
  const result = new Readability(copy).parse();
  if (!result) return null;
  return new DOMParser().parseFromString(result.content, 'text/html').body;
}

// Exploratory policy. It never reads the case ID, host name or scoring labels.
// For prose use WebXtract. On structured pages keep a clean scope in reserve:
// Readability may prune or rewrite examples before the Markdown serializer sees them.
async function routed(doc, url) {
  const copy = cloneSanitizedDocument(doc);
  if (!copy.querySelector('pre, main table, article table, [role="main"] table')) {
    return { ...await webxtract(copy, url), extractor: 'webxtract' };
  }
  return guarded(copy);
}

// Matched control for routed. Clone twice only if a structural check could change the choice.
function guarded(copy) {
  if (!copy.querySelector('pre, table')) {
    const reader = readRoot(copy);
    return { ...(reader ? unified(reader) : articleBody('', 'dom')), extractor: 'readerUnified' };
  }
  const reader = readRoot(copy.cloneNode(true));
  const scope = mainRoot(copy);
  const examples = el => Array.from(el.querySelectorAll('pre'), p => p.textContent.trim());
  const kept = reader ? examples(reader) : [];
  const source = examples(scope);
  if (!reader || source.length !== kept.length || source.some((code, i) => code !== kept[i]) ||
      scope.querySelectorAll('table').length !== reader.querySelectorAll('table').length) {
    return { ...unified(scope), extractor: 'unified' };
  }
  return { ...unified(reader), extractor: 'readerUnified' };
}

const methods = {
  current: extractPageArticle,
  dom: domCandidate,
  webxtract: (doc, url) => webxtract(cloneSanitizedDocument(doc), url),
  turndown: doc => articleBody(turndown.turndown(mainRoot(cloneSanitizedDocument(doc))), 'dom'),
  unified: doc => unified(mainRoot(cloneSanitizedDocument(doc))),
  readerUnified: doc => {
    const reader = readRoot(cloneSanitizedDocument(doc));
    return reader ? unified(reader) : articleBody('', 'dom');
  },
  routed,
  guarded: doc => guarded(cloneSanitizedDocument(doc)),
  readability: doc => {
    const result = new Readability(cloneSanitizedDocument(doc)).parse();
    return articleBody(result ? turndown.turndown(result.content) : '', 'dom');
  },
};

async function measure(id) {
  if (globalThis.sampleExecuted || isExcludedContentNode(document.body)) {
    throw new Error('Fixture execution or inaccessible document');
  }
  const begin = performance.now();
  const result = await methods[id](document, location.href);
  const ms = performance.now() - begin;
  // Never give the driver metadata, raw HTML, or the third-party response.
  const { markdown, truncated, isArticle } = result;
  if (typeof markdown !== 'string' || /LAB[\\_]*(HIDDEN|FORM|EDIT|ARIA|QUERY)/i.test(markdown)) {
    throw new Error('Missing Markdown or private canary in extraction');
  }
  return { markdown, truncated, ms, isArticle, engine: result.extractor ?? id };
}

globalThis.markdownLab = { ids: Object.keys(methods), measure };
