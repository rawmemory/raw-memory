import { copyFileSync, existsSync, mkdirSync, readdirSync, readFileSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { loadProfiles } from './feed_profiles.mjs';
import { build } from 'esbuild';

const root = resolve(import.meta.dirname, '..');
const store = process.argv.includes('--store');
const dist = resolve(root, store ? 'dist-store' : 'dist');
const profiles = loadProfiles(process.env, { release: process.argv.includes('--release') });
const define = { __READER_STORE__: String(store), __BROWSER_FEED_PROFILES__: JSON.stringify(profiles) };
mkdirSync(dist, { recursive: true });

await Promise.all([
  build({
    entryPoints: [resolve(root, store ? 'src/store/worker.ts' : 'src/background.ts')],
    define,
    bundle: true,
    minify: true,
    format: store ? 'iife' : 'esm',
    target: 'chrome120',
    outfile: resolve(dist, 'background.js'),
  }),
  ...(!store ? [build({
    entryPoints: [resolve(root, 'src/ai_metadata_main.ts')],
    bundle: true,
    minify: true,
    format: 'iife',
    target: 'chrome120',
    outfile: resolve(dist, 'ai_metadata_main.js'),
  })] : []),
  build({
    entryPoints: [resolve(root, store ? 'src/store/content.ts' : 'src/content_desktop.ts')],
    define,
    bundle: true,
    minify: true,
    format: 'iife',
    target: 'chrome120',
    outfile: resolve(dist, 'content.js'),
  }),
  build({
    entryPoints: [resolve(root, store ? 'src/store/popup.ts' : 'src/popup.ts')],
    define,
    bundle: true,
    minify: true,
    format: 'esm',
    target: 'chrome120',
    outfile: resolve(dist, 'popup.js'),
  }),
]);

if (store) {
  const local = JSON.parse(readFileSync(resolve(root, 'manifest.json'), 'utf8'));
  const { content_scripts, background, ...common } = local;
  const manifest = {
    ...common,
    background: { service_worker: background?.service_worker ?? 'background.js' },
    minimum_chrome_version: '120',
    incognito: 'not_allowed',
    permissions: ['storage', 'scripting', 'idle', 'alarms', 'contextMenus'],
    host_permissions: ['http://127.0.0.1:8765/*', 'http://127.0.0.1:8741/*'],
    optional_host_permissions: ['http://*/*', 'https://*/*'],
    description: 'Save pages, highlights and reading progress to Raw Memory on your Mac. Select what to collect before enabling site access.',
  };
  writeFileSync(resolve(dist, 'manifest.json'), JSON.stringify(manifest, null, 2) + '\n');
} else {
  copyFileSync(resolve(root, 'manifest.json'), resolve(dist, 'manifest.json'));
}
for (const file of ['popup.html', 'popup.css']) {
  copyFileSync(resolve(root, store ? 'src/store' : '.', file), resolve(dist, file));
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

console.log('Built Read for Agent MV3 extension into ' + (store ? 'dist-store/' : 'dist/'));
