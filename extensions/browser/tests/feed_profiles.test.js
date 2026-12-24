// @vitest-environment-options {"url":"https://board.example/stream"}
import { expect, it } from 'vitest';
import { feedControl } from '../src/feed_controls';
import { delimiter } from 'node:path';
import { loadProfiles, validateProfiles } from '../scripts/feed_profiles.mjs';

const profile = {
  schema: 1, name: 'Fixture', hosts: ['board.example'], routes: ['/stream', '/items/:hex24'], exclude: ['private'],
  root: 'body', card: 'section.card,.detail', text: '.heading,.description', author: '[slot=author]',
  link: 'a.cover', detailCard: '.detail', permalink: '/items/:hex24', controls: {}, semantic: ['save'],
  icons: { like: ['.heart', 'off', 'on'] },
};

it('keeps local builds offline but refuses a release with missing or substituted profiles', () => {
  expect(loadProfiles({})).toEqual([]);
  const file = 'manifest.json';
  for (const files of [[], [file], [file, file, file], [file, file, file, file]]) {
    const env = { RAW_MEMORY_FEED_PROFILES: files.join(delimiter) };
    expect(() => loadProfiles(env, { release: true })).toThrow(/all reviewed feed profiles/);
  }
});

it('rejects ambiguous hosts across recipes', () => {
  expect(validateProfiles([profile, { ...profile, hosts: ['posts.example'] }])).toHaveLength(2);
  expect(() => validateProfiles([profile, profile])).toThrow();
});

it.each([
  { script: 'mutate()' }, { controls: { like: ['a', 'a'] } }, { icons: { save: ['.a', 'on', 'on'] } },
  { card: '*:has(input)' }, { text: '[value]' }, { text: '[slot=title],*' }, { card: 'button > div' },
  { detailCard: '.other' }, { permalink: '/dynamic/:slug' }, { semantic: ['submit'] }, { link: '[onclick]' },
  { routes: ['/any/*'] }, { hosts: ['*.example'] },
])('fails closed on an invalid descriptor %o', bad => {
  expect(() => validateProfiles([{ ...profile, ...bad }])).toThrow();
});

it.each([
  [[], 'on'], ['off', []], [['off', 'off'], 'on'], ['off', ['on', 'off']],
  [['off', 'alt'], ['alt', 'on']], [['a', 'b', 'c', 'd', 'e'], 'on'],
  [['off', '#other'], 'on'], ['off', [42]], [[['off']], 'on'],
])('rejects invalid or ambiguous SVG states %o and %o', (off, on) => {
  expect(() => validateProfiles([{ ...profile, icons: { like: ['.heart', off, on] } }])).toThrow();
});

it('reads exact local SVG variants and leaves unrecognized or ambiguous states unknown', () => {
  const [rule] = validateProfiles([{ ...profile, icons: { like: ['.heart', ['off', 'off_alt'], ['on', 'on-alt']] } }]);
  const card = document.createElement('section');
  card.className = 'card';
  card.innerHTML = '<span class="heart"><svg><use xlink:href="#off_alt"></use></svg></span>';
  document.body.append(card);
  try {
    const icon = card.querySelector('use');
    const control = feedControl(icon, card, rule);
    expect(control.action).toBe('like');
    expect(control.read()).toBe(false);
    icon.setAttribute('href', '#on-alt');
    expect(control.read()).toBe(true);
    expect(feedControl(icon, card, rule).action).toBe('unlike');
    icon.setAttribute('href', 'https://board.example/ui/sprite.v1.svg#off_alt');
    expect(control.read()).toBe(false);
    icon.setAttribute('href', '/ui/sprite.svg#on');
    expect(control.read()).toBe(true);
    for (const ref of [
      '#on-extra', '#unknown', 'on', 'sprite.svg#%6fn', 'sprite.svg#on#off', 'sprite.svg?#on',
      'sprite.svg?x=1#on', 'sprite.html#on', 'javascript:icon.svg#on', 'data:image/svg+xml,icon.svg#on',
      'https://other.example/icon.svg#on', 'https://board.example:9999/icon.svg#on',
      'http://board.example/icon.svg#on', 'https://user@board.example/icon.svg#on',
      'a'.repeat(2048) + '.svg#on', 'https://[bad/icon.svg#on',
    ]) {
      icon.setAttribute('href', ref);
      expect(control.read()).toBeNull();
      expect(feedControl(icon, card, rule)).toBeUndefined();
    }
    icon.setAttribute('href', '#off');
    expect(feedControl(icon, card, profile).read()).toBe(false);
    icon.setAttribute('href', '#on');
    expect(feedControl(icon, card, profile).read()).toBe(true);
    icon.after(icon.cloneNode());
    expect(control.read()).toBeNull();
  } finally {
    card.remove();
  }
});

it('allows a detail identity check only on cards with a terminal ID', () => {
  const guarded = { ...profile, detailIdAttribute: 'post-id' };
  expect(validateProfiles([guarded])).toEqual([guarded]);
  const { detailCard, ...noDetail } = guarded;
  expect(() => validateProfiles([noDetail])).toThrow();
  expect(() => validateProfiles([{ ...guarded, permalink: '/items/:hex24/:slug' }])).toThrow();
  for (const detailIdAttribute of ['href', 'value', 'style', 'other[id]', 'data-id x', [], null]) {
    expect(() => validateProfiles([{ ...guarded, detailIdAttribute }])).toThrow();
  }
});
