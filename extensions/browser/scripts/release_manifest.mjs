import { existsSync, lstatSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';

// Keep store inputs independent of stale development builds and editor files.
export const storeFiles = Object.freeze([
  'manifest.json', 'background.js', 'content.js', 'popup.js', 'popup.css', 'popup.html',
  'icons/icon-16.png', 'icons/icon-48.png', 'icons/icon-128.png',
]);
export const files = Object.freeze([
  ...storeFiles, 'ai_metadata_main.js',
]);

export function validateManifest(manifest, allowedFiles = files) {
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
  if (manifest.manifest_version !== 3 || assets.some(name => !allowedFiles.includes(name))) {
    throw new Error('Review changed MV3 assets before packaging');
  }
}

export function releaseManifest(dist, expectedFiles = files) {
  if (!lstatSync(dist).isDirectory() || !lstatSync(resolve(dist, 'icons')).isDirectory()) {
    throw new Error('Expected real build directories');
  }
  for (const file of expectedFiles) {
    const info = lstatSync(resolve(dist, file));
    if (!info.isFile() || !info.size) throw new Error(`Missing or linked extension asset: ${file}`);
  }
  const manifest = JSON.parse(readFileSync(resolve(dist, 'manifest.json'), 'utf8'));
  validateManifest(manifest, expectedFiles);
  return manifest;
}

// Audit the emitted files, not just the build flag. A valid desktop build
// would otherwise be easy to upload as the optional-access store edition.
export function validateReader(dist, manifest) {
  const exact = (items, allowed) => Array.isArray(items) && items.length === allowed.length &&
    allowed.every(item => items.includes(item));
  if ('content_scripts' in manifest || manifest.incognito !== 'not_allowed' ||
      !exact(manifest.permissions, ['storage', 'scripting', 'idle', 'alarms', 'contextMenus']) ||
      !exact(manifest.host_permissions, ['http://127.0.0.1:8765/*', 'http://127.0.0.1:8741/*']) ||
      !exact(manifest.optional_host_permissions, ['http://*/*', 'https://*/*']) ||
      'optional_permissions' in manifest || 'externally_connectable' in manifest) {
    throw new Error('Review changed reader permissions');
  }
  if (manifest.background?.type !== undefined) {
    throw new Error('Review changed reader background format');
  }
  if (existsSync(resolve(dist, 'ai_metadata_main.js'))) {
    throw new Error('Unexpected desktop feature in ai_metadata_main.js');
  }
  const read = file => readFileSync(resolve(dist, file), 'utf8');
  const forbiddenDesktopMarkers = /\/api\/vault\/|VAULT_(?:PAIR|POLL|BLIND)|APPLY_BLIND_FILL|REPORT_ACTIVE_TAB|browser\/active-tab|X-RawMemory-Extension-Token|vaultExtensionToken|blindGrantToken|vaultSection|\/api\/v2\/ai-chat\/capture|AI_HISTORY_(?:CONTROL|READ|CHECK)|SAVE_AI_TURNS|ai_metadata_main|raw-memory:rendered-times|raw_ai_(?:local_queue|delivery_health|history|discard)_v1|data-accepted-prompt-id|data-chatgpt-assistant-response|cds-user-message-body|user-query-content|ds-assistant-message|flow-markdown-body|qk-markdown|agent-chat__list__item|hyc-component-reasoner|data-sidebar-project-mode|data-app-action-sidebar-project-row|data-virtualized-turn|settings\/archived-chats|https:\/\/chatgpt\.com\//;
  for (const file of storeFiles.filter(name => /\.(?:js|html)$/.test(name))) {
    if (forbiddenDesktopMarkers.test(read(file))) {
      throw new Error('Unexpected desktop feature in ' + file);
    }
  }
  for (const [file, markers] of [
    ['background.js', ['registerContentScripts', 'unregisterContentScripts', 'READER_DISABLE', 'permissions.request']],
    ['content.js', ['READER_STATE']],
    ['popup.js', ['READER_ENABLE', 'READER_DISABLE']],
  ]) {
    const data = read(file);
    if (!markers.every(marker => data.includes(marker))) throw new Error('Missing reader gate in ' + file);
  }
}
