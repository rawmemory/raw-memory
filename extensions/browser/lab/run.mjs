import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { createHash } from 'node:crypto';
import { build } from 'esbuild';
import { chromium } from 'playwright-core';
import { fixtures } from './fixtures.mjs';
import { score, summarize } from './score.mjs';

const repeats = Number(process.env.ROUNDS ?? 18);
if (!Number.isInteger(repeats) || repeats < 1 || repeats > 100) throw Error('Invalid ROUNDS');
const hash = s => createHash('sha256').update(s).digest('hex');
const policy = "default-src 'none'; style-src 'unsafe-inline'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'";
const samples = fixtures.map(f => ({ ...f, url: 'https://example.org/' + f.id, origin: 'synthetic' }));
const folder = process.env.SNAPSHOTS;
if (folder) {
  const manifest = JSON.parse(readFileSync(join(folder, 'cases.json'), 'utf8'));
  for (const f of manifest) {
    const url = new URL(f.url);
    if (!/^[a-z][a-z0-9-]{0,49}$/.test(f.id) || url.protocol !== 'https:' ||
        url.username || url.password || url.search || url.hash || !f.must?.length ||
        samples.some(s => s.id === f.id)) throw Error('Invalid public case');
    const bytes = readFileSync(join(folder, f.id + '.html'));
    if (hash(bytes) !== f.sha256) throw Error('Snapshot mismatch: ' + f.id);
    const html = new TextDecoder(f.charset ?? 'utf-8', { fatal: true }).decode(bytes);
    samples.push({ ...f, html, origin: 'public' });
  }
}

const bundle = await build({
  entryPoints: [join(import.meta.dirname, 'candidates.mjs')], platform: 'browser',
  bundle: true, metafile: true, format: 'esm', write: false, target: 'chrome120', minify: true,
});
const script = bundle.outputFiles[0].text;
if (!Object.keys(bundle.metafile.inputs).some(f => f.endsWith('webxtract/dist/browser.js'))) {
  throw Error('Expected the browser distribution of webxtract');
}
const browser = await chromium.launch({
  ...(process.env.CHROME_PATH ? { executablePath: process.env.CHROME_PATH } : { channel: 'chrome' }),
  headless: true, chromiumSandbox: true,
});

async function runFixture(f, index) {
  const context = await browser.newContext({ offline: true, serviceWorkers: 'block', acceptDownloads: false });
  try {
    const page = await context.newPage();
    let served = false;
    await context.route('**/*', route => {
      const req = route.request();
      if (served || !req.isNavigationRequest() || req.url() !== f.url) return route.abort();
      served = true;
      return route.fulfill({ body: f.html, contentType: 'text/html; charset=utf-8',
        headers: { 'Content-Security-Policy': policy, 'X-DNS-Prefetch-Control': 'off' } });
    });
    await page.goto(f.url, { waitUntil: 'load', timeout: 10000 });
    if (!served || page.url() !== f.url) throw Error('Unexpected navigation');
    await page.evaluate('(async () => {' + script + '\n})()');
    const inputs = await page.evaluate(({ selector, anchors }) => {
      const text = document.body.textContent.replace(/\s+/g, ' ');
      return {
        missing: anchors.map((s, i) => text.includes(s) ? -1 : i).filter(i => i !== -1),
        code: selector ? Array.from(document.querySelectorAll(selector), el => el.innerText) : [],
      };
    }, { selector: f.codeSelector, anchors: [...f.must, ...f.avoid] });
    if (inputs.missing.length) throw Error(f.id + ': missing source labels at ' + inputs.missing);
    if (f.codeSelector && (inputs.code.length !== f.codeCount || inputs.code.some(s => !s.trim()))) {
      throw Error(f.id + ': code count changed');
    }
    const codes = f.codes ?? inputs.code;
    const expected = { must: f.must.length, noise: f.avoid.length, codes: codes.length,
      links: f.links?.length ?? 0, tables: f.tables ?? 0 };
    // Rotate the order for both warmup and measured runs. Do not time scoring or IPC.
    const data = await page.evaluate(async ({ repeats, index }) => {
      const lab = globalThis.markdownLab;
      const start = document.documentElement.outerHTML;
      const results = {};
      for (let round = -2; round < repeats; round++) {
        for (let i = 0; i < lab.ids.length; i++) {
          const id = lab.ids[(index + round + 2 + i) % lab.ids.length];
          const { ms, ...r } = await lab.measure(id);
          if (round < 0) continue;
          if (!results[id]) results[id] = { ...r, times: [] };
          if (r.markdown !== results[id].markdown) throw Error(id + ': non-deterministic output');
          results[id].times.push(ms);
        }
        if (document.documentElement.outerHTML !== start) throw Error('Input DOM mutated');
      }
      return results;
    }, { repeats, index });
    const methods = {};
    for (const [id, { markdown, ...r }] of Object.entries(data)) {
      methods[id] = { ...r, length: markdown.length, ...score({ ...f, codes }, markdown) };
    }
    return {
      id: f.id, origin: f.origin, holdout: Boolean(f.holdout), group: f.group,
      sha256: f.sha256 ?? hash(f.html), expected, methods,
    };
  } finally {
    await context.close();
  }
}

try {
  const pages = [];
  for (const [index, f] of samples.entries()) {
    console.error('Measuring', f.id);
    pages.push(await runFixture(f, index));
  }
  const summary = {};
  for (const origin of new Set(pages.map(p => p.origin))) {
    const subset = pages.filter(p => p.origin === origin);
    const totals = Object.fromEntries(Object.keys(subset[0].expected).map(k => [
      k, subset.reduce((sum, p) => sum + p.expected[k], 0),
    ]));
    const methods = {};
    for (const id of Object.keys(subset[0].methods)) {
      methods[id] = summarize(subset.map(p => ({ ...p.methods[id], expected: p.expected })));
    }
    summary[origin] = { totals, methods };
  }
  console.log(JSON.stringify({ browser: browser.version(), repeats, bundle: hash(script), summary, pages }, null, 2));
} finally {
  await browser.close();
}
