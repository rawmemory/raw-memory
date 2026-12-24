// @vitest-environment node
import { expect, it } from 'vitest';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { files, releaseManifest, validateManifest } from '../scripts/release_manifest.mjs';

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
