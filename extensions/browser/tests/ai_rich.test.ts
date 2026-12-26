import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AI_TURN_LIMIT, turnBody } from '../src/ai_markdown';
import { AI_HOSTS, readAiPage } from '../src/ai_sites';

// Synthetic DOM only. Canvas returns distinct sentinels so tests can check
// binding/order without granting jsdom network or image-decoding privileges.
const page = 'https://writer.example.org/thread';
const pngHeader = 'data:image/png;base64,';
const png = 'iVBORw0KGgoAAAANSUhEUgAA';
const data = pngHeader + png;
const draw = vi.fn();
const encode = vi.fn(() => data);

function mount(html: string) {
  document.body.innerHTML = '<article>' + html + '</article>';
  return document.querySelector('article')!;
}

function loaded(img: HTMLImageElement, src = data, size = 320) {
  Object.defineProperties(img, {
    currentSrc: {value: src, configurable: true},
    naturalWidth: {value: size, configurable: true},
    naturalHeight: {value: size / 2, configurable: true},
    complete: {value: true, configurable: true},
  });
  img.getBoundingClientRect = () => new DOMRect(0, 0, 200, 100);
  return img;
}

const read = (root: Element) => turnBody(root, page, false, true);

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn());
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext')
    .mockReturnValue({drawImage: draw} as unknown as CanvasRenderingContext2D);
  vi.spyOn(HTMLCanvasElement.prototype, 'toDataURL').mockImplementation(encode);
});

afterEach(() => {
  expect(fetch).not.toHaveBeenCalled();
  document.body.replaceChildren();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  draw.mockReset();
  encode.mockReset();
});

describe('consented message previews', () => {
  it('preserves authored content in the offline benchmark for every web adapter', async () => {
    const script = '../scripts/ai-site-fixtures.mjs';
    const {siteFixtures} = await import(script);
    const fixtures: {html:string; url:string; provider:string}[] = siteFixtures(png);
    expect(fixtures.map(s => s.provider).sort()).toEqual(Object.keys(AI_HOSTS).sort());
    for (const {html, url, provider} of fixtures) {
      document.documentElement.innerHTML = html;
      const img = document.querySelector('img')!;
      loaded(img, img.src);
      const result = readAiPage(document, url, 'live', true);
      expect(result, provider).toMatchObject({
        provider, session:'fixture-session', title:'Fixture ' + provider, incomplete:false,
        turns:[
          {id:'fixture-q', role:'user', at:1700000000000, text:'Synthetic prompt'},
          {id:'fixture-a', role:'assistant', at:1700000001000, attachments:1, images:[{position:1,png}]},
        ],
      });
      const answer = result!.turns[1].text;
      for (const part of ['Synthetic answer', '| A | B |', '| 2 | 3 |', '```ts\nlet n = 1;\n  n++;\n```', '$x^2$', '[图片 1]']) {
        expect(answer, provider).toContain(part);
      }
      expect(answer).not.toMatch(/Excluded|data:image/);
    }
  });

  it('leaves the default text-only contract untouched without even reading the source', () => {
    const root = mount('Before<img alt="private_label">After');
    const source = vi.spyOn(HTMLImageElement.prototype, 'currentSrc', 'get');
    expect(turnBody(root, page)).toEqual({text:'BeforeAfter', attachments:1});
    expect(source).not.toHaveBeenCalled();
    expect(draw).not.toHaveBeenCalled();
    expect(read(mount('plain\ntext'))).toEqual({text:'plain\ntext'});
  });

  it('saves image-only prompts and never emits a source, link, filename, alt or handler', () => {
    const root = mount('<a href="https://cdn.example.org/private"><img title="private" ' +
      'alt="private" onload="private()"></a><div data-testid="image-attachment">' +
      'private file<span><img alt="private"></span><button><img></button></div>');
    const images = [...root.querySelectorAll('img')];
    images.forEach(img => loaded(img, 'https://cdn.example.org/private.png?sig=private'));
    expect(read(root)).toEqual({
      text:'[图片 1][图片 2]', attachments:2, images:[{position:1,png}, {position:2,png}],
    });
    expect(draw.mock.calls.map(args => args[0])).toEqual(images.slice(0, 2));
  });

  it('keeps the image position inside a formatted message and excludes author controls', () => {
    const root = mount('<p>Before <strong>first</strong> <img> after</p>' +
      '<blockquote>quoted</blockquote><ol start="3"><li>third<ul><li>nested</li></ul></li></ol>' +
      '<pre><button>copy</button><code class="language-ts">a\n  b</code></pre>' +
      '<table><tr><th>column</th></tr><tr><td>row</td></tr></table>' +
      '<span class="katex"><math><annotation encoding="application/x-tex">x^2</annotation></math>' +
      '<span>duplicate</span></span><script>private</script>');
    loaded(root.querySelector('img')!);
    const result = read(root);
    expect(result.text).toContain('Before **first** [图片 1] after');
    expect(result.text).toContain('> quoted');
    expect(result.text).toContain('3. third\n   - nested');
    expect(result.text).toContain('```ts\na\n  b\n```');
    expect(result.text).toContain('| column |\n| --- |\n| row |');
    expect(result.text).toContain('$x^2$');
    expect(result.text).not.toMatch(/copy|duplicate|private/);
    expect(result.images).toEqual([{position:1,png}]);
  });

  it('does not read hidden, decorative, action, tool, tracking-pixel or draft images', () => {
    const root = mount('safe' + [
      'hidden', 'aria-hidden="true"', 'style="display:none"', 'style="visibility:hidden"', 'style="opacity:0"',
      'contenteditable', 'data-message-role="tool"', 'role="toolbar"', 'data-sensitive',
      'data-private', 'class="avatar"', 'class="icon"', 'data-testid="thinking"',
    ].map(attrs => '<div ' + attrs + '><img></div>').join('') +
      '<button><img></button><img role="presentation"><img width="1"><img><img height="12">');
    const images = [...root.querySelectorAll('img')];
    images.forEach(img => loaded(img));
    loaded(images.at(-2)!, data, 2);
    expect(read(root)).toEqual({text:'safe'});
    expect(draw).not.toHaveBeenCalled();
  });

  it.each([
    'blob:https://writer.example.org/not-readable', 'http://cdn.example.org/image.png',
    'https://127.0.0.1/image.png', 'https://writer.invalid@cdn.example.org/image.png',
    'https://cdn.example.org/asset', 'https://cdn.example.org/asset.svg',
    'https://cdn.example.org/image.png?format=%2573vg', 'https://cdn.example.org/pixel.gif',
    'https://track.example.org/asset.png',
    'data:image/svg+xml;base64,PHN2Zy8+', 'data:image/png;base64,PHN2Zy8+',
    'data:image/png;base64,%malformed',
  ])('marks an untrusted or unsupported source as missing without drawing it (%s)', src => {
    const root = mount('<img>');
    loaded(root.querySelector('img')!, src);
    expect(read(root)).toEqual({text:'[图片 1]', attachments:1});
    expect(draw).not.toHaveBeenCalled();
  });

  it('honors browser MIME evidence on extensionless and mislabeled assets', () => {
    const root = mount('<img><img>');
    loaded(root.querySelectorAll('img')[0], 'https://cdn.example.org/preview');
    loaded(root.querySelectorAll('img')[1], 'https://cdn.example.org/incorrect.jpg');
    vi.spyOn(window, 'performance', 'get').mockReturnValue({
      getEntriesByName: (src: string) => [{contentType: src.endsWith('.jpg') ? 'image/svg+xml' : 'image/webp'}],
    } as unknown as Performance);
    expect(read(root).images).toEqual([{position:1,png}]);
    expect(draw).toHaveBeenCalledTimes(1);
  });

  it('reports a pending image, a tainted canvas and a file without renumbering the good preview', () => {
    const root = mount('<img><img><div data-file-id="ignored">ignored</div><img>');
    const images = [...root.querySelectorAll('img')];
    loaded(images[1], 'https://cdn.example.org/external.jpg');
    loaded(images[2]);
    encode.mockImplementationOnce(() => { throw new DOMException('unavailable', 'SecurityError'); });
    expect(read(root)).toEqual({
      text:'[图片 1][图片 2][图片 3]', attachments:4, images:[{position:3,png}],
    });
    expect(read(root).images).toEqual([{position:3,png}]);
    expect(encode).toHaveBeenCalledTimes(2);
    loaded(images[0]);
    expect(read(root).images).toEqual([{position:1,png},{position:3,png}]);
  });

  it('caches per live element and invalidates on src, dimensions, load and error', () => {
    const root = mount('<img><img>');
    const [a, b] = [...root.querySelectorAll('img')];
    loaded(a);
    loaded(b);
    read(root);
    read(root);
    expect(encode).toHaveBeenCalledTimes(2);
    loaded(a, 'https://cdn.example.org/other.png');
    read(root);
    loaded(b, data, 128);
    read(root);
    a.dispatchEvent(new Event('load'));
    b.dispatchEvent(new Event('error'));
    read(root);
    expect(encode).toHaveBeenCalledTimes(6);
  });

  it('does not reuse a cached preview while a replacement is pending or shrunk to an icon', () => {
    const root = mount('<img>');
    const image = loaded(root.querySelector('img')!);
    expect(read(root).images).toEqual([{position:1,png}]);
    image.src = 'https://cdn.example.org/replacement.png';
    expect(read(root)).toEqual({text:'[图片 1]', attachments:1});
    loaded(image, image.src);
    image.getBoundingClientRect = () => new DOMRect(0, 0, 16, 16);
    expect(read(root)).toEqual({text:''});
    expect(encode).toHaveBeenCalledTimes(1);
  });

  it('checks the current domain policy before cache reads and leaves gaps at the original positions', () => {
    const root = mount('<strong>prompt</strong> <img> <img> <img>');
    const [a, b, c] = [...root.querySelectorAll('img')];
    loaded(a, 'https://a.media.example.org/image.png');
    loaded(b, 'https://cdn.example.org/b.jpg');
    loaded(c, data);
    const blocked = ['MEDIA.EXAMPLE.ORG'];
    const filtered = () => turnBody(root, page, false, true, blocked);
    expect(filtered()).toEqual({
      text:'**prompt** [图片 1] [图片 2] [图片 3]', attachments:3,
      images:[{position:2,png},{position:3,png}],
    });
    expect(draw.mock.calls.map(args => args[0])).toEqual([b,c]);
    blocked.push('cdn.example.org');
    expect(filtered()).toEqual({
      text:'**prompt** [图片 1] [图片 2] [图片 3]', attachments:3, images:[{position:3,png}],
    });
    expect(draw).toHaveBeenCalledTimes(2);
    blocked.length = 0;
    expect(filtered().images).toHaveLength(3);
    expect(draw.mock.calls.map(args => args[0])).toEqual([b,c,a,b]);
  });

  it('downscales proportionally, bounds encoding attempts and does not truncate base64', () => {
    const root = mount('<img><img>');
    root.querySelectorAll('img').forEach(img => loaded(img, data, 4096));
    const tooBig = pngHeader + 'a'.repeat(192 * 1024 + 4);
    encode.mockReturnValueOnce(tooBig).mockReturnValueOnce(data).mockReturnValue(tooBig);
    expect(read(root).images).toEqual([{position:1,png}]);
    expect(encode).toHaveBeenCalledTimes(5);
    const [, , , w, h] = draw.mock.calls[0];
    expect(w).toBeLessThanOrEqual(1600);
    expect(w * h).toBeLessThanOrEqual(1_000_000);
    expect(w / h).toBeCloseTo(2);
    expect(draw.mock.calls[1][3]).toBeLessThan(w);
  });

  it('bounds per-message previews by both count and encoded size', () => {
    const root = mount('<img>'.repeat(9));
    root.querySelectorAll('img').forEach(img => loaded(img));
    expect(read(root).images).toHaveLength(6);
    expect(draw).toHaveBeenCalledTimes(6);
    const next = mount('<img>'.repeat(3));
    next.querySelectorAll('img').forEach(img => loaded(img));
    encode.mockReturnValue(pngHeader + 'a'.repeat(192 * 1024));
    const result = read(next);
    expect(result.images).toHaveLength(2);
    expect(result.attachments).toBe(3);
    expect(result.text).toContain('[图片 3]');
  });

  it('does not deliver orphan previews when their text is cut off or ambiguous', () => {
    for (const content of ['x'.repeat(AI_TURN_LIMIT), '[图片 1]', '[图片 1]' + 'x'.repeat(AI_TURN_LIMIT)]) {
      const root = mount(content + '<img>');
      loaded(root.querySelector('img')!);
      expect(read(root).images).toBeUndefined();
    }
  });
});
