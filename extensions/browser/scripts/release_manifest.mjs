import { lstatSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';

// Keep store inputs independent of stale development builds and editor files.
export const files = Object.freeze([
  'manifest.json', 'background.js', 'content.js', 'popup.js', 'popup.css', 'popup.html',
  'icons/icon-16.png', 'icons/icon-48.png', 'icons/icon-128.png',
]);

export function validateManifest(manifest) {
  for (const [key, limit] of [['name', 75], ['description', 132]]) {
    const text = manifest[key];
    if (typeof text !== 'string' || !text.trim() || text.length > limit || /[<>\r\n]/.test(text)) {
      throw new Error(`Invalid extension ${key} (plain text, at most ${limit} characters)`);
    }
  }
  const parts = String(manifest.version).split('.');
  if (typeof manifest.version !== 'string' || parts.length > 4 || !parts.some(Number) ||
      parts.some(n => !/^(0|[1-9]\d{0,4})$/.test(n) || Number(n) > 65535)) {
    throw new Error('Invalid extension version');
  }
  const assets = [
    manifest.background?.service_worker, manifest.action?.default_popup,
    ...Object.values(manifest.action?.default_icon ?? {}), ...Object.values(manifest.icons ?? {}),
    ...(manifest.content_scripts ?? []).flatMap(script => [...(script.js ?? []), ...(script.css ?? [])]),
  ];
  if (manifest.manifest_version !== 3 || assets.some(name => !files.includes(name))) {
    throw new Error('Review changed MV3 assets before packaging');
  }
}

export function releaseManifest(dist) {
  if (!lstatSync(dist).isDirectory() || !lstatSync(resolve(dist, 'icons')).isDirectory()) {
    throw new Error('Expected real build directories');
  }
  for (const file of files) {
    const info = lstatSync(resolve(dist, file));
    if (!info.isFile() || !info.size) throw new Error(`Missing or linked extension asset: ${file}`);
  }
  const manifest = JSON.parse(readFileSync(resolve(dist, 'manifest.json'), 'utf8'));
  validateManifest(manifest);
  return manifest;
}
