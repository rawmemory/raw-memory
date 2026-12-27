// @vitest-environment node
import { expect, it } from 'vitest';
import { buildSync } from 'esbuild';
import { execFileSync } from 'node:child_process';
import { cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { files, releaseManifest, storeFiles, validateManifest, validateReader } from '../scripts/release_manifest.mjs';

const manifest = JSON.parse(readFileSync(new URL('../manifest.json', import.meta.url), 'utf8'));

it('keeps the shipped metadata within the store limits', () => {
  expect(manifest.incognito).toBe('not_allowed');
  expect(() => validateManifest(manifest)).not.toThrow();
  expect(() => validateManifest({ ...manifest, name: 'n'.repeat(75), description: 'a'.repeat(132) })).not.toThrow();
  expect(() => validateManifest({ ...manifest, content_scripts: [{ js: ['content.js'] }, { js: ['visible-content.js'] }] }, [...files, 'visible-content.js'])).not.toThrow();
  for (const change of [
    { name: 'a'.repeat(76) }, { description: 'a'.repeat(133) }, { description: ' ' },
    { version: '1.04' }, { version: '0' }, { version: '65536' }, { version: '../extra' },
    { content_scripts: [{ js: ['unreviewed.js'] }] },
  ]) {
    expect(() => validateManifest({ ...manifest, ...change })).toThrow();
  }
});

it('includes just the reviewed assets and refuses symlinks, including linked icon directories', () => {
  const dir = mkdtempSync(join(tmpdir(), 'mv3-review-'));
  try {
    mkdirSync(join(dir, 'icons'));
    for (const file of files) writeFileSync(join(dir, file), 'fixture');
    writeFileSync(join(dir, 'manifest.json'), JSON.stringify(manifest));
    writeFileSync(join(dir, 'unrelated.local'), 'leftover');
    expect(releaseManifest(dir)).toEqual(manifest);
    expect(files).toHaveLength(10);
    expect(storeFiles).toHaveLength(9);
    expect(files).not.toContain('unrelated.local');
    rmSync(join(dir, 'popup.js'));
    expect(() => releaseManifest(dir)).toThrow();
    symlinkSync('unrelated.local', join(dir, 'popup.js'));
    expect(() => releaseManifest(dir)).toThrow(/linked/);
    rmSync(join(dir, 'icons'), { recursive: true });
    symlinkSync('.', join(dir, 'icons'), 'dir');
    expect(() => releaseManifest(dir)).toThrow(/directories/);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

it('preserves the reviewed store restriction on feed evidence even after the separate assistant opt-in', () => {
  const profile = { hosts: ['stream.example'], routes: ['/home'], exclude: ['private'] };
  const build = buildSync({
    stdin: {
      contents: `
        export { readerVisibility } from './src/store/policy';
        export { observationPrivacy, excerptPrivacy, hasObservationScope } from './src/observation_privacy';
        export { mayDeliver } from './src/observations';
        export { DEFAULT_SETTINGS } from './src/types';
      `, resolveDir: process.cwd(),
    },
    define: { __READER_STORE__: 'true', __BROWSER_FEED_PROFILES__: JSON.stringify([profile]) },
    bundle: true, write: false, format: 'iife', globalName: 'reader', target: 'chrome120',
  });
  const reader = new Function(build.outputFiles[0].text + '\nreturn reader;')();
  const desktop = { tier: 'shareable', device_bound: true, locked: true };
  expect(reader.hasObservationScope(desktop)).toBe(false);
  for (const readerShare of [true, false]) {
    const settings = { ...reader.DEFAULT_SETTINGS, trackFeed: true, readerShare };
    for (const kind of ['feed_view', 'feed_reaction', 'excerpt']) {
      const event = { kind, content: { url: 'https://stream.example/home' },
        privacy: kind === 'excerpt' ? reader.excerptPrivacy('shareable', true) : reader.observationPrivacy() };
      reader.readerVisibility(event, settings);
      expect(event.privacy).toEqual({ tier: 'local_only' });
      expect(reader.mayDeliver(event, settings)).toBe(true);
      expect(reader.mayDeliver({ ...event, privacy: desktop }, settings)).toBe(false);
      expect(reader.mayDeliver(event, { ...settings, trackFeed: false })).toBe(false);
    }
  }
});

it('builds a reader with only optional web access and no desktop pairing or autofill', async () => {
  // Exercise the real compiler flags in isolation. Do not overwrite an unpacked
  // extension or require private files or network access in CI.
  const root = new URL('../', import.meta.url);
  const dir = mkdtempSync(new URL('node_modules/.reader-test-', root));
  try {
    for (const file of ['scripts', 'src', 'manifest.json', 'icons']) {
      cpSync(new URL(file, root), join(dir, file), { recursive: true });
    }
    execFileSync(process.execPath, ['scripts/build.mjs', '--store'], {
      cwd: dir, env: { ...process.env, RAW_MEMORY_FEED_PROFILE: '', RAW_MEMORY_FEED_PROFILES: '' },
    });
    const dist = join(dir, 'dist-store');
    const output = releaseManifest(dist, storeFiles);
    expect(existsSync(join(dist, 'ai_metadata_main.js'))).toBe(false);
    expect(() => validateReader(dist, output)).not.toThrow();
    expect(output.content_scripts).toBeUndefined();
    expect(output.permissions).not.toContain('tabs');
    expect(output.background).toEqual({ service_worker: 'background.js' });
    expect(output.background.type).toBeUndefined();
    // P1-21: Verify compiled store worker refuses fallback context-menu clip on an unloaded pre-consent tab
    const workerCode = readFileSync(join(dist, 'background.js'), 'utf8');
    let menuClickHandler;
    const badgeCalls = [];
    const fetchCalls = [];
    const localData = {
      context_hub_settings_v1: {
        hubUrl: 'http://127.0.0.1:8765',
        ownerToken: '',
        browserLabel: '',
        enabled: true,
        sidebarEnabled: false,
        trackReading: true,
        trackObjects: false,
        trackFeed: false,
        trackLinks: false,
        recordActivity: false,
        minDwellMs: 30000,
        blockedDomains: [],
        clipPrivacyTier: 'local_only',
        readerDisclosure: 1,
        readerSession: 'aaaaaaaa-1234-4567-8888-123456789abc',
        readerShare: false,
      },
    };
    const origChrome = globalThis.chrome;
    const origFetch = globalThis.fetch;
    try {
      globalThis.fetch = async (...args) => { fetchCalls.push(args); return new Response('{}'); };
      globalThis.chrome = {
        runtime: {
          id: 'store-ext',
          getURL: p => `chrome-extension://store-ext/${p}`,
          onInstalled: { addListener: () => {} },
          onStartup: { addListener: () => {} },
          onMessage: { addListener: () => {} },
        },
        permissions: { contains: async () => true, onRemoved: { addListener: () => {} } },
        storage: {
          local: {
            get: async k => ({ [k]: structuredClone(localData[k]) }),
            set: async obj => Object.assign(localData, structuredClone(obj)),
          },
          session: { get: async () => ({}), set: async () => {}, clear: async () => {} },
        },
        alarms: { get: async () => null, create: () => {}, clear: async () => true, onAlarm: { addListener: () => {} } },
        idle: { setDetectionInterval: () => {}, queryState: async () => 'active', onStateChanged: { addListener: () => {} } },
        windows: { WINDOW_ID_NONE: -1, get: async () => ({}), getLastFocused: async () => ({}), onFocusChanged: { addListener: () => {} }, onRemoved: { addListener: () => {} } },
        tabs: {
          sendMessage: async () => { throw new Error('Receiving end does not exist'); },
          query: async () => [],
          onActivated: { addListener: () => {} },
          onRemoved: { addListener: () => {} },
          onUpdated: { addListener: () => {} },
        },
        contextMenus: {
          removeAll: cb => cb?.(),
          create: (_p, cb) => cb?.(),
          onClicked: { addListener: fn => { menuClickHandler = fn; } },
        },
        commands: { onCommand: { addListener: () => {} } },
        action: {
          setBadgeText: async arg => { badgeCalls.push(arg); },
          setBadgeBackgroundColor: async () => {},
        },
      };
      new Function(workerCode)();
      expect(typeof menuClickHandler).toBe('function');
      menuClickHandler(
        {
          menuItemId: 'raw-memory-clip-selection',
          editable: false,
          frameId: 0,
          pageUrl: 'https://preconsent.example/doc',
          selectionText: 'Sensitive pre-consent text',
        },
        { id: 77, url: 'https://preconsent.example/doc', title: 'Pre-consent', incognito: false },
      );
      await new Promise(r => setTimeout(r, 25));
      expect(fetchCalls).toEqual([]);
      expect(localData.context_hub_event_spool_v1).toBeUndefined();
      expect(badgeCalls).toContainEqual({ tabId: 77, text: '!' });
    } finally {
      globalThis.chrome = origChrome;
      globalThis.fetch = origFetch;
    }
    for (const change of [
      { content_scripts: [] }, { incognito: 'spanning' }, { externally_connectable: {} },
      { permissions: [...output.permissions, 'tabs'] }, { optional_permissions: ['history'] },
      { host_permissions: [...output.host_permissions, 'https://*/*'] }, { optional_host_permissions: [] },
    ]) {
      expect(() => validateReader(dist, { ...output, ...change })).toThrow(/permissions/);
    }
    expect(() =>
      validateReader(dist, { ...output, background: { service_worker: 'background.js', type: 'module' } }),
    ).toThrow(/background format/);
    writeFileSync(join(dist, 'content.js'), 'READER_STATE APPLY_BLIND_FILL');
    expect(() => validateReader(dist, output)).toThrow(/desktop/);
    for (const marker of [
      'data-accepted-prompt-id',
      'data-chatgpt-assistant-response',
      'cds-user-message-body',
      'user-query-content',
      'ds-assistant-message',
      'flow-markdown-body',
      'qk-markdown',
      'agent-chat__list__item',
      'hyc-component-reasoner',
      'data-sidebar-project-mode',
      'data-app-action-sidebar-project-row',
      'data-virtualized-turn',
      'settings/archived-chats',
      'https://chatgpt.com/',
      'AI_HISTORY_READ',
      'raw_ai_local_queue_v1',
      'raw_ai_history_v1',
    ]) {
      writeFileSync(join(dist, 'content.js'), `READER_STATE "${marker}"`);
      expect(() => validateReader(dist, output)).toThrow(/desktop/);
    }
    writeFileSync(join(dist, 'content.js'), 'empty');
    expect(() => validateReader(dist, output)).toThrow(/gate/);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

it('excludes all AI scraping selectors and backfill URLs from every compiled store bundle', () => {
  const root = new URL('../', import.meta.url);
  const dir = mkdtempSync(new URL('node_modules/.reader-store-isolation-', root));
  try {
    for (const file of ['scripts', 'src', 'manifest.json', 'icons']) {
      cpSync(new URL(file, root), join(dir, file), { recursive: true });
    }
    execFileSync(process.execPath, ['scripts/build.mjs', '--store'], {
      cwd: dir, env: { ...process.env, RAW_MEMORY_FEED_PROFILE: '', RAW_MEMORY_FEED_PROFILES: '' },
    });
    const dist = join(dir, 'dist-store');
    const output = releaseManifest(dist, storeFiles);
    expect(() => validateReader(dist, output)).not.toThrow();
    const forbidden = [
      'data-accepted-prompt-id',
      'data-chatgpt-assistant-response',
      'cds-user-message-body',
      'user-query-content',
      'ds-assistant-message',
      'flow-markdown-body',
      'qk-markdown',
      'agent-chat__list__item',
      'hyc-component-reasoner',
      'data-sidebar-project-mode',
      'data-app-action-sidebar-project-row',
      'data-virtualized-turn',
      'settings/archived-chats',
      'https://chatgpt.com/',
      'AI_HISTORY_READ',
      'AI_HISTORY_CHECK',
      'AI_HISTORY_CONTROL',
      'SAVE_AI_TURNS',
      'raw_ai_local_queue_v1',
      'raw_ai_delivery_health_v1',
      'raw_ai_history_v1',
      'raw-memory:rendered-times',
    ];
    for (const file of ['content.js', 'background.js', 'popup.js']) {
      const code = readFileSync(join(dist, file), 'utf8');
      for (const marker of forbidden) {
        expect(code, `${file} must not bundle ${marker}`).not.toContain(marker);
      }
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
