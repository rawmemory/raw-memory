import { expect, it } from 'vitest';
import { validateProfiles } from '../scripts/feed_profiles.mjs';

const profile = {
  schema: 1, name: 'Fixture', hosts: ['board.example'], routes: ['/stream', '/items/:hex24'], exclude: ['private'],
  root: 'body', card: 'section.card,.detail', text: '.heading,.description', author: '[slot=author]',
  link: 'a.cover', detailCard: '.detail', permalink: '/items/:hex24', controls: {}, semantic: ['save'],
  icons: { like: ['.heart', 'off', 'on'] },
};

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
