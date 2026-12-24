import { afterEach, describe, expect, it } from 'vitest';
import { extractPageArticle } from '../src/extractor';

const url = 'https://docs.example.org/guide/start';
const intro = '<p>Read the example carefully. The second paragraph explains the exact formatting of the output.</p>';

afterEach(() => {
  document.body.replaceChildren();
  document.head.replaceChildren();
});

describe('structural checks during normal page capture', () => {
  it('keeps repeated samples in order, indented lines, code language, headings and table cells', () => {
    const sample = '<pre><code class="language-python"><span>if ok:</span>\n<span>    run()</span></code></pre>';
    document.body.innerHTML = `<main><article><h1>Instructions</h1>${intro}
      <h2>Start here</h2>${sample}<h2>Repeat</h2>${sample}
      <table><thead><tr><th>Input</th><th>Output</th></tr></thead>
      <tbody><tr><td>example</td><td>ready</td></tr></tbody></table>
      <section class="article-footer">footer-noise</section></article></main>`;
    const original = document.body.innerHTML;
    const page = extractPageArticle(document, url);
    expect(page.extractor).toMatch(/^(dom|readability)_gfm$/);
    expect(page.markdown.match(/if ok:\n    run\(\)/g)).toHaveLength(2);
    expect(page.markdown).toContain('```python');
    expect(page.markdown).toContain('## Repeat');
    expect(page.markdown).toContain('| example | ready |');
    expect(page.markdown).not.toContain('footer-noise');
    expect(document.body.innerHTML).toEqual(original);
  });

  it('does not restore editor, hidden, form or secret data in the source fallback', () => {
    document.head.innerHTML = '<style>.masked{display:none}</style>';
    document.body.innerHTML = `<main><article>${intro}
      <div role="textbox"><pre>private-draft</pre></div>
      <form><pre>private-form</pre></form>
      <pre><code><span>visible()</span><span class="masked">private-hidden</span></code></pre>
      <pre><code><div>alpha</div><div>  beta</div></code></pre>
      <p><a href="next">Next section</a> <a href="next?token=private-link">Help</a>
      <a href="javascript:alert(1)">Example</a></p>
    </article></main>`;
    const page = extractPageArticle(document, url);
    expect(page.markdown).toContain('visible()');
    expect(page.markdown).toContain('alpha\n  beta');
    expect(page.markdown).toContain('https://docs.example.org/guide/next');
    expect(JSON.stringify(page)).not.toMatch(/private-|javascript:/);
  });

  it('does not promote unreviewed lazy URLs or discard text next to a code wrapper', () => {
    document.body.innerHTML = `<main><article>${intro}
      <pre>prefix<code><div>one</div><div>two</div></code>suffix</pre>
      <img class="lazy" alt="diagram" src="/safe.jpg" data-src="http://example.org/unsafe.png">
      <figure data-src="https://example.org/generated.png"><figcaption>Visible text</figcaption></figure>
      <p>Additional details about this document and the links in it.</p>
    </article></main>`;
    const { markdown } = extractPageArticle(document, url);
    expect(markdown).toContain('prefix');
    expect(markdown).toContain('suffix');
    expect(markdown).toContain('https://docs.example.org/safe.jpg');
    expect(markdown).not.toMatch(/unsafe.png|generated.png/);
  });

  it('keeps native rendered Markdown first and leaves plain articles on their old path', () => {
    document.body.innerHTML = `<main><article class="markdown-body">${intro}<pre>run()</pre></article></main>`;
    expect(extractPageArticle(document, url).extractor).toBe('dom_markdown');
    document.body.innerHTML = `<main><article>${intro}</article></main>`;
    expect(extractPageArticle(document, url).extractor).not.toMatch(/_gfm$/);
  });
});

it('recovers visible open-shadow examples after hydration without light children or editor contents', () => {
  document.body.innerHTML = `<main>${intro}<h2><!--private-marker-->Example</h2>
    <sample-view>private-unslotted</sample-view><p>Next steps after the example.</p>
    <sample-view hidden></sample-view><sample-view></sample-view></main>`;
  const [shown, hidden, closed] = document.querySelectorAll('sample-view');
  const shadow = shown.attachShadow({ mode: 'open' });
  shadow.innerHTML = `<button>private-toolbar</button>
    <div role="textbox"><pre>private-draft</pre></div>
    <pre class="brush: html example"><code><span>&lt;main&gt;</span>
  ok<span aria-hidden="true">private-hidden</span></code></pre>
    <pre contenteditable>private-editor</pre>`;
  hidden.attachShadow({ mode: 'open' }).innerHTML = '<pre>private-hidden-host</pre>';
  closed.attachShadow({ mode: 'closed' }).innerHTML = '<pre>private-closed</pre>';
  const page = extractPageArticle(document, url);
  expect(page.markdown).toContain('```html\n<main>\n  ok\n```');
  expect(page.markdown).toContain('## Example');
  expect(page.markdown).toContain('Next steps');
  expect(JSON.stringify(page)).not.toContain('private-');
  expect(shown.textContent).toBe('private-unslotted');
});
