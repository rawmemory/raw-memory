import { copyFileSync, existsSync, mkdirSync, readdirSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { build } from 'esbuild';

const root = resolve(import.meta.dirname, '..');
const dist = resolve(root, 'dist');
const profiles = [];
// A community profile supplies only scoped selectors. Never evaluate plugin
// scripts or fetch configuration on a user's machine.
if (process.env.RAW_MEMORY_FEED_PROFILE) {
  const p = JSON.parse(readFileSync(process.env.RAW_MEMORY_FEED_PROFILE, 'utf8'));
  const selector = /^(?:main|article|section|div)?(?:\[(?:data-testid|role)=[A-Za-z0-9_-]+\])?$/;
  const route = /^\/(?:(?:[a-zA-Z0-9_-]+|:user|:id)(?:\/(?:[a-zA-Z0-9_-]+|:user|:id))*)?$/;
  const keys = ['schema', 'name', 'hosts', 'routes', 'exclude', 'permalink', 'controls',
    'root', 'card', 'text', 'author'];
  if (!p || Object.keys(p).some(k => !keys.includes(k)) ||
      p.schema !== 1 || typeof p.name !== 'string' || p.name.length > 96 ||
      !Array.isArray(p.hosts) || !p.hosts.length || !Array.isArray(p.routes) || !p.routes.length ||
      !Array.isArray(p.exclude) || !p.controls || typeof p.controls !== 'object' || Array.isArray(p.controls) ||
      !p.hosts.every(x => typeof x === 'string' && /^[a-z0-9.-]+\.[a-z]+$/.test(x)) ||
      !p.exclude.every(x => typeof x === 'string' && /^[\w-]+$/.test(x)) ||
      ![...p.routes, p.permalink].every(x => typeof x === 'string' && x.length <= 150 && route.test(x)) ||
      !p.permalink.split('/').includes(':id') ||
      !Object.entries(p.controls).every(([key, pair]) =>
        ['like', 'save', 'repost'].includes(key) && Array.isArray(pair) && pair.length === 2 && pair[0] !== pair[1]) ||
      ![p.root, p.card, p.text, p.author, ...Object.values(p.controls).flat()].every(
        x => typeof x === 'string' && x.length && x.length <= 128 && selector.test(x))) {
    throw new Error('Invalid browser observer profile');
  }
  profiles.push(p);
}
const define = { __BROWSER_FEED_PROFILES__: JSON.stringify(profiles) };
mkdirSync(dist, { recursive: true });

await Promise.all([
  build({
    entryPoints: [resolve(root, 'src/background.ts')],
    define,
    bundle: true,
    format: 'esm',
    target: 'chrome120',
    outfile: resolve(dist, 'background.js'),
  }),
  build({
    entryPoints: [resolve(root, 'src/content.ts')],
    define,
    bundle: true,
    format: 'iife',
    target: 'chrome120',
    outfile: resolve(dist, 'content.js'),
  }),
  build({
    entryPoints: [resolve(root, 'src/popup.ts')],
    define,
    bundle: true,
    format: 'esm',
    target: 'chrome120',
    outfile: resolve(dist, 'popup.js'),
  }),
]);

copyFileSync(resolve(root, 'manifest.json'), resolve(dist, 'manifest.json'));
for (const file of ['popup.html', 'popup.css']) {
  copyFileSync(resolve(root, file), resolve(dist, file));
}

const iconsSrc = resolve(root, 'icons');
if (existsSync(iconsSrc)) {
  const iconsDist = resolve(dist, 'icons');
  mkdirSync(iconsDist, { recursive: true });
  for (const name of readdirSync(iconsSrc)) {
    if (name.endsWith('.png')) {
      copyFileSync(resolve(iconsSrc, name), resolve(iconsDist, name));
    }
  }
}

console.log('Built Read for Agent MV3 extension into dist/');
