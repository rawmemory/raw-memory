import { copyFileSync, existsSync, mkdirSync, readdirSync } from 'node:fs';
import { resolve } from 'node:path';
import { loadProfiles } from './feed_profiles.mjs';
import { build } from 'esbuild';

const root = resolve(import.meta.dirname, '..');
const dist = resolve(root, 'dist');
const profiles = loadProfiles(process.env, { release: process.argv.includes('--release') });
const define = { __BROWSER_FEED_PROFILES__: JSON.stringify(profiles) };
mkdirSync(dist, { recursive: true });

await Promise.all([
  build({
    entryPoints: [resolve(root, 'src/background.ts')],
    define,
    bundle: true,
    minify: true,
    format: 'esm',
    target: 'chrome120',
    outfile: resolve(dist, 'background.js'),
  }),
  build({
    entryPoints: [resolve(root, 'src/content.ts')],
    define,
    bundle: true,
    minify: true,
    format: 'iife',
    target: 'chrome120',
    outfile: resolve(dist, 'content.js'),
  }),
  build({
    entryPoints: [resolve(root, 'src/popup.ts')],
    define,
    bundle: true,
    minify: true,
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
