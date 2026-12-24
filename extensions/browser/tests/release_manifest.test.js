// @vitest-environment node
import { expect, it } from 'vitest';
import { execFileSync } from 'node:child_process';
import { cpSync, mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { files, releaseManifest, validateManifest, validateReader } from '../scripts/release_manifest.mjs';

const manifest = JSON.parse(readFileSync(new URL('../manifest.json', import.meta.url), 'utf8'));

it('keeps the shipped metadata within the store limits', () => {
  expect(() => validateManifest(manifest)).not.toThrow();
  expect(() => validateManifest({ ...manifest, name: 'n'.repeat(75), description: 'a'.repeat(132) })).not.toThrow();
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
    expect(files).toHaveLength(9);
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

it('builds a reader with only optional web access and no desktop pairing or autofill', () => {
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
    const output = releaseManifest(dist);
    expect(() => validateReader(dist, output)).not.toThrow();
    expect(output.content_scripts).toBeUndefined();
    expect(output.permissions).not.toContain('tabs');
    for (const change of [
      { content_scripts: [] }, { incognito: 'spanning' }, { externally_connectable: {} },
      { permissions: [...output.permissions, 'tabs'] }, { optional_permissions: ['history'] },
      { host_permissions: [...output.host_permissions, 'https://*/*'] }, { optional_host_permissions: [] },
    ]) {
      expect(() => validateReader(dist, { ...output, ...change })).toThrow(/permissions/);
    }
    writeFileSync(join(dist, 'content.js'), 'READER_STATE APPLY_BLIND_FILL');
    expect(() => validateReader(dist, output)).toThrow(/desktop/);
    writeFileSync(join(dist, 'content.js'), 'empty');
    expect(() => validateReader(dist, output)).toThrow(/gate/);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
