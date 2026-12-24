// @vitest-environment-options {"url":"https://observer.example/feed","pretendToBeVisual":true}
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  OBJECT_SELECTOR, classifyControl, objectIdentity, objectRoot, privateContext, resolveObject,
} from '../src/object_semantics';

function body(markup: string): Element {
  document.body.innerHTML = markup;
  return document.body.firstElementChild!;
}
afterEach(() => {
  vi.restoreAllMocks();
  document.body.replaceChildren();
});

describe('scope and identity of semantic objects', () => {
  it('keeps nested comments separate from their parent and extracts the nearest own evidence', () => {
    const root = body('<article><h1>Outer</h1><a rel="author" href="/writers/2">Reporter</a>' +
      '<a href="/entries/1?utm_source=test"><time>Thursday</time></a>' +
      '<p>Hello</p><div role=comment data-comment-id="4"><p>First</p>' +
      '<section itemprop="comment"><a itemprop="url" href="/entries/1/replies/6">Last</a>' +
      '<span itemprop="author">Observer</span><button><svg></svg>Upvote</button></section></div></article>');
    expect(resolveObject(root)).toMatchObject({
      source: 'permalink', url: 'https://observer.example/entries/1', author: 'Reporter', text: 'Outer Hello',
    });
    const comment = root.querySelector('[role=comment]')!;
    expect(resolveObject(comment)).toMatchObject({ source: 'identifier', type: 'comment', author: '', text: 'First' });
    const target = objectRoot(root.querySelector('svg')!)!;
    expect(target).toBe(root.querySelector('section'));
    expect(resolveObject(target)).toMatchObject({
      url: 'https://observer.example/entries/1/replies/6', author: 'Observer', text: 'Last', type: 'comment',
    });
    for (const el of [root, comment, target]) expect(objectIdentity(el)).toBe(resolveObject(el)!.ref);
  });

  it('extracts a bounded rendered heading, byline and explicit publication date only from this object', () => {
    const card = body('<article><div hidden><h2>Private</h2></div><h2 rel=author>Byline</h2>' +
      '<header><h2><a href="/entry/4">Harbor <strong>lights</strong></a><button>Like</button></h2></header>' +
      '<aside role=comment><h1>Other headline</h1><time pubdate datetime="2024-01-01T12:00Z"></time></aside>' +
      '<time itemprop=dateModified datetime="2024-01-02T12:00Z"></time>' +
      '<time itemprop=datePublished datetime="2024-01-03T20:00:00+08:00"></time><h3>More details</h3></article>');
    expect(resolveObject(card)).toMatchObject({
      title: 'Harbor lights', author: 'Byline', text: 'Harbor lights More details',
      url: 'https://observer.example/entry/4', published: Date.parse('2024-01-03T12:00:00Z'),
    });
    expect(resolveObject(card.querySelector('[role=comment]')!)?.title).toBe('Other headline');
  });

  it.each(['2024-01-03', '2024-01-03T12:00', '2999-01-03T12:00Z', 'bad'])(
    'never guesses publication time from %s', stamp => {
      const card = body('<article>Text<time itemprop=datePublished datetime="' + stamp + '"></time></article>');
      expect(resolveObject(card)?.published).toBeUndefined();
      expect(resolveObject(card)?.title).toBe('');
    },
  );

  it('keeps local identity stable across long headings and redacts title secrets', () => {
    const card = body('<article><p>' + 'A'.repeat(760) + '</p><h1>' + '词'.repeat(200) + '</h1></article>');
    const item = resolveObject(card)!;
    expect(item.title).toHaveLength(160);
    expect(item.text).toHaveLength(512);
    expect(item.truncated).toBe(true);
    expect(objectIdentity(card)).toBe(item.ref);
    const secret = body('<article><h3>Weather token=PRIVATE</h3><p>Public</p></article>');
    expect(resolveObject(secret)?.title).not.toContain('PRIVATE');
    const player = body('<video title="/signed/movie.mp4?signature=PRIVATE"></video>');
    expect(resolveObject(player)).toMatchObject({ title: '', text: '' });
  });

  it('does not merge recycled or identical local rows, even when only a non-permalink link changes', () => {
    const feed = body('<ul role="feed"><li>Something <a href="/one">related</a><button>Like</button></li>' +
      '<li>Something <a href="/one">related</a></li></ul>');
    const row = feed.firstElementChild!;
    const first = resolveObject(row)!;
    expect(first).toMatchObject({ source: 'local', type: 'post', text: 'Something related' });
    expect(first.ref).toMatch(/^[a-f0-9]{16}$/);
    expect(objectIdentity(feed.lastElementChild!)).not.toBe(first.ref);
    row.querySelector('button')!.textContent = 'Unlike';
    expect(objectIdentity(row)).toBe(first.ref);
    row.querySelector('a')!.href = '/two';
    const second = objectIdentity(row);
    expect(second).not.toBe(first.ref);
    row.firstChild!.textContent = 'Else';
    expect(objectIdentity(row)).not.toBe(second);
    row.remove();
    expect(resolveObject(row)).toBeNull();
  });

  it('finds plain heading cards on demand without broadening passive observation to all list rows', () => {
    const row = body('<li><h2><a href="/objects/3">Telescope</a></h2><button>Save</button></li>');
    expect(row.matches(OBJECT_SELECTOR)).toBe(false);
    expect(objectRoot(row.lastElementChild!)).toBe(row);
    expect(resolveObject(row)).toMatchObject({ source: 'permalink', text: 'Telescope', url: 'https://observer.example/objects/3' });
    const plain = body('<section><p>Not a card</p><button>Save</button></section>');
    expect(objectRoot(plain.lastElementChild!)).toBeNull();
    expect(resolveObject(plain)).toBeNull();
    const panel = body('<section><li><h3><a href="/row/1">Row</a></h3></li><button>Save</button></section>');
    expect(objectRoot(panel.lastElementChild!)).toBeNull();
  });

  it.each([
    ['/user/5'], ['/authors/5'], ['/entries?a=7'], ['/entries/1#comment-5'], ['#reply'],
    ['/password-reset/unsafe'], ['/messages/2'], ['/media/player.m3u8'], ['/media/player%2Emp4'],
    ['https://elsewhere.example/entries/3'],
    ['https://name:value@observer.example/object'], ['javascript:void(0)'],
  ])('does not treat unsafe, foreign, ambiguous or author URL %s as an object', href => {
    const card = body('<article><h2><a>Title</a></h2></article>');
    card.querySelector('a')!.setAttribute('href', href);
    const resolved = resolveObject(card)!;
    expect(resolved.source).toBe('local');
    expect(resolved.url).toBeUndefined();
  });

  it('avoids competing destinations and author links, prioritizes explicit permalinks, and notices changes', () => {
    const card = body('<article><h2><a href="/one">One</a><a href="/two">Two</a></h2>' +
      '<a rel="author bookmark" href="/writers/1">Byline</a><a href="/footnote">Footnote</a></article>');
    expect(resolveObject(card)?.source).toBe('local');
    const a = card.querySelector('a')!;
    a.rel = 'bookmark';
    const one = resolveObject(card)!;
    expect(one.url).toBe('https://observer.example/one');
    a.href = '/new';
    expect(objectIdentity(card)).not.toBe(one.ref);
  });

  it('keeps structured products, posts and standalone media scoped, without exposing raw IDs or stream URLs', () => {
    const product = body('<div itemtype="https://schema.org/Product" itemid="/products/44"><h3>Camera</h3></div>');
    expect(resolveObject(product)).toMatchObject({ type: 'product', url: 'https://observer.example/products/44' });
    const post = body('<div data-post-id="internal-01">Question</div>');
    expect(resolveObject(post)).toMatchObject({ type: 'post', source: 'identifier' });
    expect(JSON.stringify(resolveObject(post))).not.toContain('internal-01');
    const before = objectIdentity(post);
    post.setAttribute('data-post-id', 'internal-02');
    expect(objectIdentity(post)).not.toBe(before);
    for (const tag of ['video', 'audio']) {
      const player = body('<' + tag + ' title="Ocean" src="/stream?token=PRIVATE"></' + tag + '>');
      const clip = resolveObject(player)!;
      expect(clip).toMatchObject({ type: tag, source: 'local', text: 'Ocean' });
      expect(JSON.stringify(clip)).not.toContain('stream');
      player.setAttribute('src', '/second');
      expect(objectIdentity(player)).not.toBe(clip.ref);
    }
  });

  it('omits hidden text, forms, private areas, control text and secrets and caps the result', () => {
    const card = body('<article><h2>Safe</h2><span hidden>PRIVATE</span><div role=log>PRIVATE</div>' +
      '<form>PRIVATE<input value="PRIVATE"></form><span contenteditable>PRIVATE</span>' +
      '<div style="opacity:0">PRIVATE</div><script>PRIVATE</script><button>PRIVATE</button>' +
      '<dialog open>PRIVATE</dialog><div role=button>PRIVATE</div><p>password=PRIVATE</p>' +
      '<a rel=author>' + 'A'.repeat(140) + '</a><p>' + '书'.repeat(5000) + '</p></article>');
    const object = resolveObject(card)!;
    expect(JSON.stringify(object)).not.toContain('PRIVATE');
    expect(object.text).toContain('Safe');
    expect(object.text).toHaveLength(512);
    expect(object.author).toHaveLength(96);
    expect(object.truncated).toBe(true);
  });

  it('ignores hidden permalinks and drops cookie-like content', () => {
    const card = body('<article><div style="visibility:hidden"><a rel=bookmark href="/hidden">Private</a></div>' +
      '<p>Public</p><code>Cookie: session=private; extra=private</code></article>');
    expect(resolveObject(card)).toMatchObject({ text: 'Public [REDACTED_SECRET]', source: 'local' });
  });

  it('skips body text and style reads when rechecking a stable identity', () => {
    const card = body('<article><a rel="bookmark" href="/entry/17">Entry</a>' + '<span>word</span>'.repeat(55) + '</article>');
    const ref = resolveObject(card)!.ref;
    const style = vi.spyOn(window, 'getComputedStyle');
    const text = vi.spyOn(Text.prototype, 'substringData');
    expect(objectIdentity(card)).toBe(ref);
    expect(style.mock.calls.length).toBeLessThan(8);
    expect(text).not.toHaveBeenCalled();
  });

  it('bounds work inside giant cards and never scans unrelated page elements', () => {
    const card = body('<article><h1>Visible item</h1>' + '<span>word</span>'.repeat(1000) +
      '<a rel=bookmark href="/tail">tail</a></article>' + '<p>rest</p>'.repeat(5000));
    const style = vi.spyOn(window, 'getComputedStyle');
    expect(resolveObject(card)).toMatchObject({ source: 'local', truncated: true });
    expect(style.mock.calls.length).toBeLessThan(150);
  });
});

describe('recognizing a control without storing its label', () => {
  it.each([
    ['<button aria-label="点赞" aria-pressed=true>❤</button>', 'unlike', true],
    ['<button aria-label="12 Likes. Like" aria-pressed=false></button>', 'like', false],
    ['<button aria-label="取消喜欢"></button>', 'unlike', true],
    ['<button>收藏 12</button>', 'save', null],
    ['<button aria-labelledby=action></button><span id=action>Remove bookmark</span>', 'unsave', true],
    ['<div role=button data-state=off title="Repost"></div>', 'repost', false],
    ['<button>取消转发</button>', 'unrepost', true],
    ['<button><svg><title>Upvote</title></svg></button>', 'upvote', null],
    ['<button><svg aria-label="Remove upvote"></svg></button>', 'unupvote', true],
    ['<button aria-pressed=false>Downvote this comment</button>', 'downvote', false],
    ['<button>取消踩</button>', 'undownvote', true],
    ['<div role=switch aria-checked="false">关注</div>', 'follow', false],
    ['<button>Unfollow</button>', 'unfollow', true],
  ])('classifies %s', (markup, action, state) => {
    expect(classifyControl(body(String(markup)))).toEqual({ action, state });
  });

  it.each([
    '<button aria-pressed=false>Unlike</button>', '<button aria-pressed=mixed>Like</button>',
    '<button aria-pressed=true aria-checked=false>Like</button>', '<button>Share</button>',
    '<button>Save changes</button>', '<button>Like a photo?</button>', '<button>♥</button>',
    '<button type=submit>Save</button>', '<button disabled>Save</button>', '<a>Like</a>',
    '<button aria-labelledby=missing>Like</button>', '<button><span hidden>Save</span></button>',
  ])('declines ambiguous, disabled, synthetic or unsafe labels %s', markup => {
    expect(classifyControl(body(markup))).toBeNull();
  });

  it.each(['form', 'dialog open', 'section data-private', 'section role=log', 'section contenteditable',
    'section aria-label="Direct messages"', 'section class=chat', 'section style="display:none"'])(
    'excludes objects and actions within %s', wrapper => {
      const root = body('<' + wrapper + '><article>Private<button>Save</button></article></' + wrapper.split(' ')[0] + '>');
      const card = root.querySelector('article')!;
      const button = root.querySelector('button')!;
      expect(privateContext(button)).toBe(true);
      expect(classifyControl(button)).toBeNull();
      expect(resolveObject(card)).toBeNull();
      expect(objectRoot(button)).toBeNull();
    });
});
