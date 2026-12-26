// @vitest-environment node
import { expect, it } from 'vitest';
import { cpSync, mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { execFileSync } from 'node:child_process';
import { join } from 'node:path';
import { addManualSaving } from '../scripts/visible-chat.mjs';
import { files, releaseManifest } from '../scripts/release_manifest.mjs';

it('only adds a manual file reader to a staged desktop copy, without expanding origins or changing the worker', async () => {
  const root = new URL('../', import.meta.url);
  const dir = mkdtempSync(new URL('node_modules/.visible-test-', root));
  const read = (base, file) => readFileSync(join(dir, base, file), 'utf8');
  try {
    for (const src of ['scripts', 'src', 'icons', 'manifest.json', 'popup.css', 'popup.html']) {
      cpSync(new URL(src, root), join(dir, src), { recursive: true });
    }
    const env = { ...process.env, RAW_MEMORY_FEED_PROFILE: '', RAW_MEMORY_FEED_PROFILES: '' };
    const node = args => execFileSync(process.execPath, args, { cwd: dir, env, stdio: 'pipe' });
    expect(() => node(['scripts/package.mjs', '--store', '--visible-chat'])).toThrow(/desktop only/);
    node(['scripts/build.mjs']);
    const desktop = releaseManifest(join(dir, 'dist'));
    cpSync(join(dir, 'dist'), join(dir, 'manual'), { recursive: true });
    const extra = await addManualSaving(dir, join(dir, 'manual'));
    const output = JSON.parse(read('manual', 'manifest.json'));
    const { validateManifest } = await import('../scripts/release_manifest.mjs');
    expect(() => validateManifest(output, [...files, ...extra])).not.toThrow();
    expect(() => validateManifest({ ...output, description: 'x'.repeat(133) }, [...files, ...extra])).toThrow();
    expect(extra).toEqual(['visible-content.js', 'visible-popup.js']);
    expect(files).toHaveLength(10);
    expect(output.permissions).toEqual(desktop.permissions);
    expect(output.host_permissions).toEqual(desktop.host_permissions);
    expect(output.incognito).toEqual('not_allowed');
    expect(output.content_scripts).toHaveLength(desktop.content_scripts.length + 1);
    expect(output.content_scripts[0]).toEqual(desktop.content_scripts[0]);
    const chat = output.content_scripts.at(-1);
    expect(chat.js).toEqual([extra[0]]);
    expect(chat.all_frames).toBeUndefined();
    expect(chat.matches.every(o => /^https:\/\/[a-z0-9.-]+\/\*$/.test(o))).toBe(true);
    expect(output.externally_connectable).toBeUndefined();
    expect(output.web_accessible_resources).toBeUndefined();
    for (const file of ['content.js', 'popup.js', 'background.js']) {
      expect(read('manual', file)).toEqual(read('dist', file));
      expect(read('dist', file)).not.toMatch(/visible-chat-v1|READ_VISIBLE_CHAT_ONCE/);
    }
    expect(read('dist', 'popup.html')).not.toContain('visibleChat');
    expect(read('manual', 'popup.html')).toContain('id="visibleChat" hidden');
    for (const file of extra) {
      const code = read('manual', file);
      expect(code).not.toMatch(/fetch\(|XMLHttpRequest|sendBeacon|storage\.local\.set|MutationObserver|setInterval\(|\/api\//);
      expect(code).toContain('READ_VISIBLE_CHAT_ONCE');
    }
    expect(read('manual', 'visible-popup.js')).toContain('visible-chat-v1');
    node(['scripts/build.mjs', '--store']);
    await expect(addManualSaving(dir, join(dir, 'dist-store'))).rejects.toThrow(/desktop origins/);
    for (const file of ['content.js', 'popup.js', 'popup.html', 'background.js']) {
      expect(read('dist-store', file)).not.toMatch(/visible-chat-v1|READ_VISIBLE_CHAT_ONCE|visibleChat/);
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}, 30000);
