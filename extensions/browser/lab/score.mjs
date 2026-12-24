import { marked } from 'marked';

// Ignore source line-ending conventions, never collapse indentation or internal whitespace in code.
const codeKey = s => s.replace(/\r\n?/g, '\n').replace(/^\n|\n$/g, '');
const compact = s => s.replace(/\s+/gu, ' ').trim();

export function score(spec, markdown) {
  const links = new Set(), code = [], text = [];
  let tables = 0;
  marked.walkTokens(marked.lexer(markdown), t => {
    if (t.type === 'code') code.push(codeKey(t.text));
    if (t.type === 'table') tables++;
    if (t.type === 'link') {
      try { links.add(new URL(t.href, spec.url).href); } catch { /* Not a usable link. */ }
    }
    if (['text', 'codespan', 'escape', 'code'].includes(t.type) && !t.tokens) text.push(t.text);
  });
  const body = compact(text.join(' '));
  const hits = list => list.filter(needle => body.includes(compact(needle))).length;
  const matched = (spec.codes ?? []).filter(expected => {
    const i = code.indexOf(codeKey(expected));
    if (i < 0) return false;
    code.splice(i, 1);
    return true;
  });
  return {
    must: hits(spec.must), noise: hits(spec.avoid), codes: matched.length,
    links: (spec.links ?? []).filter(link => links.has(link)).length,
    tables: Math.min(spec.tables ?? 0, tables),
  };
}

export function percentiles(times) {
  const sorted = [...times].sort((a, b) => a - b);
  const pick = p => sorted[Math.ceil(p * sorted.length) - 1];
  return { p50: pick(.5), p95: pick(.95), max: sorted.at(-1) };
}

export function summarize(results) {
  const total = key => results.reduce((s, result) => s + result[key], 0);
  return {
    pages: results.length, must: total('must'), noise: total('noise'), codes: total('codes'),
    links: total('links'), tables: total('tables'),
    empty: results.filter(r => r.length === 0).length,
    truncated: results.filter(r => r.truncated).length,
    allAnchors: results.filter(r => r.must === r.expected.must && !r.noise).length,
    ...percentiles(results.flatMap(r => r.times)),
  };
}
