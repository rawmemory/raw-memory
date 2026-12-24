import assert from 'node:assert/strict';
import { test } from 'node:test';
import { score, summarize, percentiles } from './score.mjs';

const spec = { url: 'https://example.org/start', must: ['read me'], avoid: ['hidden'] };
const fenced = text => ['```js', text, '```'].join('\n');

test('URLs do not count as visible text, relative links are resolved', () => {
  const result = score({ ...spec, links: ['https://example.org/hidden'] }, '[read me](/hidden)');
  assert.deepEqual(result, { must: 1, noise: 0, codes: 0, tables: 0, links: 1 });
});

test('each code block may satisfy only one reference, retaining indentation and line breaks', () => {
  const code = 'if (ok) {\n  work()\n}';
  const example = { ...spec, codes: [code, code] };
  assert.equal(score(example, fenced(code)).codes, 1);
  assert.equal(score(example, fenced(code.replace('  ', ' '))).codes, 0);
  assert.equal(score(example, fenced(code.replaceAll('\n', '\r\n'))).codes, 1);
  assert.equal(score(example, code).codes, 0);
});

test('table structure and retained text are separate checks', () => {
  const tab = { ...spec, tables: 1 };
  assert.equal(score(tab, 'read me | hidden').tables, 0);
  const result = score(tab, '| a | b |\n|---|---|\n| read me | hidden |');
  assert.deepEqual([result.tables, result.must, result.noise], [1, 1, 1]);
});

test('empty attempts remain in denominator and percentiles use nearest rank', () => {
  const row = { ...score(spec, ''), expected: { must: 1 }, length: 0, times: [9, 2] };
  const result = summarize([row]);
  assert.equal(result.allAnchors, 0);
  assert.equal(result.pages, 1);
  assert.equal(result.empty, 1);
  assert.deepEqual(percentiles([9, 2, 7, 8]), { p50: 7, p95: 9, max: 9 });
});
