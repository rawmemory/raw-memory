import { afterEach, describe, expect, it } from 'vitest';
import {
  extractCleanMarkdownFromRoot,
  extractPageArticle,
  extractPageArticleAsync,
  findSameOriginMarkdownAlternates,
  isExcludedContentNode,
  isExcludedInteractionNode,
  isExcludedSelection,
} from '../src/extractor';
import {
  canonicalizeUrl,
  containsInlineSecret,
  isDomainBlocked,
  redactInlineSecrets,
  sanitizeActiveTabPayload,
  sanitizeArticleUrl,
} from '../src/sanitizer';

const PAGE = 'https://docs.example.test/guide';
const ARTICLE = '公开的合成测试文档，包含浏览器可见正文，保留段落及相关链接。'.repeat(4);
const ALTERNATE = '<link rel="alternate" type="text/markdown" href="/guide.md">';
const initialUrl = location.href;

afterEach(() => {
  document.getSelection()?.removeAllRanges();
  document.head.replaceChildren();
  document.body.replaceChildren();
  document.designMode = 'off';
  history.replaceState(null, '', initialUrl);
});

describe('published page text and excluded regions', () => {
  it.each(['', 'markdown-body'])('excludes hidden and editable subtrees before parsing "%s"', (className) => {
    document.head.innerHTML = '<style>.concealed { display:none } .transparent { opacity:0 }</style>';
    document.body.innerHTML = `
      <section class="concealed"><h1>omitted-heading</h1><article>${'omitted-sibling'.repeat(120)}</article></section>
      <article class="${className}">
        <h1>公开标题<span hidden>omitted-title</span></h1><p>${ARTICLE}</p>
        <p class="transparent">omitted-opacity</p><p style="visibility:hidden">omitted-visibility</p>
        <aside aria-hidden="true">omitted-aria</aside><div inert>omitted-inert</div>
        <div contenteditable="plaintext-only"><div contenteditable="false">omitted-editor</div></div>
        <div role="textbox"><p>omitted-textbox</p></div>
        <form>omitted-form<textarea>omitted-textarea</textarea></form>
        <div id="context-hub-contextual-sidebar-host">omitted-extension</div>
        <ul><li>公开项目<ul hidden><li>omitted-nested-list</li></ul></li><li hidden>omitted-item</li></ul>
        <table><tbody hidden><tr><td>omitted-row</td></tr></tbody>
          <tbody><tr><td>公开栏目</td><td hidden>omitted-cell</td></tr></tbody></table>
        <pre>public_code()<span class="concealed">omitted-code</span></pre>
        <details><summary>More</summary>omitted-details</details>
      </article>`;
    const original = document.body.innerHTML;
    const extracted = extractPageArticle(document, PAGE);
    expect(extracted.contentSource).toBe('dom');
    expect(extracted.markdown).toContain('公开的合成测试文档');
    expect(extracted.originalChars).toBe(extracted.markdown.length);
    expect(extracted.truncated).toBe(false);
    expect(JSON.stringify(extracted)).not.toContain('omitted-');
    expect(extractCleanMarkdownFromRoot(document.body)).not.toContain('omitted-');
    expect(document.body.innerHTML).toBe(original);
  });

  it('respects slot visibility and ignores light children with no slot', () => {
    document.body.innerHTML = `<main><doc-view><p slot="shown">${ARTICLE}</p>
      <article slot="secret">${'omitted-slot'.repeat(24)}</article>
      <article>${'omitted-other'.repeat(24)}</article></doc-view></main>`;
    const host = document.querySelector('doc-view')!;
    const shadow = host.attachShadow({ mode: 'open' });
    shadow.innerHTML = '<article class="markdown-body"><slot name="shown"></slot><slot name="secret" hidden></slot></article>';
    expect(isExcludedContentNode(host.querySelector('p'))).toBe(false);
    expect(isExcludedContentNode(host.querySelector('article'))).toBe(true);
    const extracted = extractPageArticle(document, PAGE);
    expect(extracted.markdown).toContain(ARTICLE);
    expect(extracted.markdown).not.toContain('omitted-');
  });

  it('never reads edits or live checkbox state from a Markdown view', () => {
    document.body.innerHTML = `<textarea id="read-only-cursor-text-area">${ARTICLE}</textarea>`;
    document.querySelector('textarea')!.value = 'omitted-edited'.repeat(16);
    const published = extractPageArticle(document, PAGE + '.md');
    expect(published).toMatchObject({ contentSource: 'embedded_markdown', markdown: ARTICLE });
    document.body.innerHTML = `<form><textarea id="read-only-cursor-text-area">${ARTICLE}</textarea></form>
      <div contenteditable><script type="text/markdown">${ARTICLE}</script></div>
      <ul><li><input type="checkbox">公开项目</li></ul>`;
    document.querySelector('input')!.checked = true;
    expect(extractPageArticle(document, PAGE + '.md').markdown).toBe('- [ ] 公开项目');
    document.designMode = 'on';
    expect(extractPageArticle(document, PAGE).contentSource).toBe('empty');
  });

  it('permits an anonymous button action without making the label extractable', () => {
    document.body.innerHTML = '<button><svg><path/></svg>Title</button><form><button>Submit</button></form>';
    const button = document.querySelector('button')!;
    expect(isExcludedContentNode(button)).toBe(true);
    expect(isExcludedInteractionNode(button)).toBe(false);
    expect(isExcludedInteractionNode(button.querySelector('path'))).toBe(false);
    expect(isExcludedInteractionNode(document.querySelector('form button'))).toBe(true);
    expect(isExcludedInteractionNode(null)).toBe(true);
  });

  it.each(['contenteditable', 'role="textbox"', 'hidden', 'id="raw-memory-clip-toast"'])(
    'rejects a selection spanning %s even with ordinary endpoints',
    (attribute) => {
      document.body.innerHTML = `<p>Before</p><div ${attribute}>Excluded</div><p>After</p>`;
      const selection = document.getSelection()!;
      const start = document.querySelector('p')!.firstChild!;
      const end = document.querySelector('p:last-child')!.firstChild!;
      expect(isExcludedContentNode(document.querySelector('div')!.firstChild)).toBe(true);
      expect(isExcludedInteractionNode(document.querySelector('div')!)).toBe(true);
      selection.setBaseAndExtent(start, 0, start, 4);
      expect(isExcludedSelection(selection)).toBe(false);
      selection.setBaseAndExtent(end, 2, start, 0);
      expect(isExcludedSelection(selection)).toBe(true);
      selection.collapse(start, 0);
      expect(isExcludedSelection(selection)).toBe(true);
    },
  );
});

describe('page content provenance and bounds', () => {
  it('distinguishes absence, publisher metadata, structured content and late rendered DOM', () => {
    expect(extractPageArticle(document, PAGE)).toMatchObject({
      contentSource: 'empty', markdown: '', originalChars: 0, truncated: false,
    });
    document.body.innerHTML = '<main>Loading…</main>';
    document.head.innerHTML = `<meta name="description" content="${ARTICLE}">`;
    expect(extractPageArticle(document, PAGE)).toMatchObject({ contentSource: 'metadata', markdown: ARTICLE });
    document.head.innerHTML += `<script type="application/ld+json">{"articleBody":"Structured ${ARTICLE}"}</script>`;
    expect(extractPageArticle(document, PAGE)).toMatchObject({
      contentSource: 'json_ld', markdown: 'Structured ' + ARTICLE,
    });
    document.body.innerHTML = `<article>Rendered ${ARTICLE}</article>`;
    const result = extractPageArticle(document, PAGE);
    expect(result.contentSource).toBe('dom');
    expect(result.markdown).toContain('Rendered');
    expect(result.markdown).not.toContain('Structured');
  });

  it('reports the cleaned length at the capture limit and never splits an emoji', () => {
    const pre = document.createElement('pre');
    document.body.append(pre);
    pre.textContent = 'A'.repeat(60_000);
    expect(extractPageArticle(document, PAGE + '.md')).toMatchObject({
      contentSource: 'native_document', originalChars: 60_000, truncated: false,
    });
    pre.textContent = 'A'.repeat(59_999) + '🌍end';
    const result = extractPageArticle(document, PAGE + '.md');
    expect(result).toMatchObject({ originalChars: 60_004, truncated: true });
    expect(result.markdown).toBe('A'.repeat(59_999));
  });

  it('guards both successful and failed fetches against navigation while awaiting Markdown', async () => {
    document.head.innerHTML = ALTERNATE;
    for (const failure of [false, true]) {
      const result = await extractPageArticleAsync(document, PAGE, {
        fetchFn: async () => {
          history.replaceState(null, '', '?route=' + String(failure));
          document.body.innerHTML = `<main>Another page ${ARTICLE}</main>`;
          if (failure) throw new Error('interrupted');
          return new Response(ARTICLE, { headers: { 'Content-Type': 'text/markdown' } });
        },
      });
      expect(result).toMatchObject({ contentSource: 'empty', markdown: '', title: '' });
    }
  });

  it('checks alternate identity again and omits cookies and referrers', async () => {
    document.head.innerHTML = ALTERNATE;
    let options: RequestInit | undefined;
    const fetchFn: typeof fetch = async (_, init) => {
      options = init;
      return new Response('Alternate ' + ARTICLE, { headers: { 'Content-Type': 'text/markdown' } });
    };
    const valid = await extractPageArticleAsync(document, PAGE, { fetchFn });
    expect(options).toMatchObject({ credentials: 'omit', referrerPolicy: 'no-referrer', redirect: 'error' });
    expect(valid).toMatchObject({ contentSource: 'alternate_markdown', markdownSourceUrl: PAGE + '.md' });
    document.body.innerHTML = `<main>Updated ${ARTICLE}</main>`;
    const updated = await extractPageArticleAsync(document, PAGE, {
      fetchFn: async (...args) => {
        document.head.replaceChildren();
        return fetchFn(...args);
      },
    });
    expect(updated.contentSource).toBe('dom');
    expect(updated.markdown).toContain('Updated');
  });

  it('cancels oversized alternates during streaming and falls back to published DOM', async () => {
    document.head.innerHTML = ALTERNATE;
    document.body.innerHTML = `<main>Published ${ARTICLE}</main>`;
    let cancelled = false;
    const oversized = new ReadableStream<Uint8Array>({
      start(controller) { controller.enqueue(new Uint8Array(250_001).fill(65)); },
      cancel() { cancelled = true; },
    });
    const result = await extractPageArticleAsync(document, PAGE, {
      fetchFn: async () => new Response(oversized, { headers: { 'Content-Type': 'text/markdown' } }),
    });
    expect(cancelled).toBe(true);
    expect(result.contentSource).toBe('dom');
    expect(result.markdown).toContain('Published');
  });

  it('skips alternate discovery inside editors, including a late transition to document editing', async () => {
    document.body.innerHTML = `<div contenteditable>${ALTERNATE}</div>`;
    expect(findSameOriginMarkdownAlternates(document, PAGE)).toEqual([]);
    document.head.innerHTML = ALTERNATE;
    const result = await extractPageArticleAsync(document, PAGE, {
      fetchFn: async () => {
        document.designMode = 'on';
        return new Response(ARTICLE, { headers: { 'Content-Type': 'text/markdown' } });
      },
    });
    expect(result.contentSource).toBe('empty');
  });
});

describe('URL and metadata privacy', () => {
  it('retains a useful page identity without credentials, tracking or fragments', () => {
    const url = PAGE + '/%74oken/omitted-path?accessToken=omitted-query&q=topic&next=%3Fpassword%3Domitted-inner#section';
    expect(canonicalizeUrl(url)).toBe(PAGE + '/%74oken/[REDACTED]?q=topic');
    expect(canonicalizeUrl(PAGE + '/%2574oken/omitted?uTm_campaign=omitted&SeSsIoN=omitted')).toBe(
      PAGE + '/%2574oken/[REDACTED]',
    );
    expect(sanitizeArticleUrl(new URL(url))).toBe(PAGE + '/%74oken/[REDACTED]?q=topic#section');
    expect(sanitizeActiveTabPayload({ url })?.url).toBe(PAGE + '/%74oken/[REDACTED]');
    expect(redactInlineSecrets('See ' + PAGE + '?utm_campaign=omitted-tracker#chapter')).toBe('See ' + PAGE + '#chapter');
    expect(isDomainBlocked('https://[::ffff:127.0.0.1]/')).toBe(true);
    expect(isDomainBlocked(PAGE.replace('.test/', '.test./'), ['example.test'])).toBe(true);
  });

  it('scrubs publisher metadata, visible links, images and raw Markdown before export', () => {
    const marker = 'sk-' + 'x'.repeat(24);
    document.head.innerHTML = `<title>${marker}</title><meta name="author" content="${marker}">
      <meta property="og:site_name" content="${marker}"><meta name="description" content="${PAGE}?token=omitted-description">`;
    document.body.innerHTML = `<article class="markdown-body"><p>${ARTICLE}</p>
      <a href="/intro?password=omitted-auth&amp;q=topic#section">Open</a>
      <img src="/image.png?sig=omitted-image" alt="chart"></article>`;
    const article = extractPageArticle(document, PAGE);
    expect(article.markdown).toContain('/intro?q=topic#section');
    expect(JSON.stringify(article)).not.toContain(marker);
    expect(JSON.stringify(article)).not.toContain('omitted-');
    document.body.innerHTML = `<pre>${ARTICLE} [Open](${PAGE}?apiKey=omitted-link)
      [Relative](../notes?clientSecret=omitted-relative) [Encoded](/token%2Fomitted-path)</pre>`;
    expect(JSON.stringify(extractPageArticle(document, PAGE + '.md'))).not.toContain('omitted-');
  });

  it('redacts the whole private-key block, including truncated blocks', () => {
    const begin = ['-----BEGIN', 'PRIVATE KEY-----'].join(' ');
    const end = begin.replace('BEGIN', 'END');
    const raw = [begin, 'omitted-payload', end, 'Public', begin, 'omitted-truncated'].join('\n');
    expect(redactInlineSecrets(raw)).toBe('[REDACTED_SECRET]\nPublic\n[REDACTED_SECRET]');
  });

  it('masks credentials identified by field names without requiring a vendor-specific prefix', () => {
    const raw = 'Authorization: Bearer omitted-header\n{"client_secret":"omitted value"}\naccessToken=omitted-token';
    expect(containsInlineSecret(raw)).toBe(true);
    expect(redactInlineSecrets(raw)).not.toContain('omitted');
    expect(redactInlineSecrets('Reset your password before continuing.')).toBe('Reset your password before continuing.');
  });

  it('avoids alternate requests with sensitive path segments', () => {
    document.head.innerHTML = ALTERNATE;
    expect(findSameOriginMarkdownAlternates(document, PAGE + '/token/omitted')).toEqual([]);
    expect(findSameOriginMarkdownAlternates(document, PAGE + '#access_token=omitted')).toEqual([]);
    document.head.querySelector('link')!.href = PAGE + '/reset-password/omitted.md';
    expect(findSameOriginMarkdownAlternates(document, PAGE)).toEqual([]);
  });
});
