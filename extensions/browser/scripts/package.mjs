import { createHash } from 'node:crypto';
import { execFileSync } from 'node:child_process';
import {
  chmodSync, copyFileSync, mkdirSync, mkdtempSync, readFileSync, renameSync, rmSync,
  utimesSync, writeFileSync,
} from 'node:fs';
import { resolve } from 'node:path';
import { files, releaseManifest, storeFiles, validateManifest, validateReader } from './release_manifest.mjs';

const root = resolve(import.meta.dirname, '..');
const store = process.argv.includes('--store');
const visible = process.argv.includes('--visible-chat');
if (visible && store) throw new Error('Manual chat saving is desktop only');
const dist = resolve(root, store ? 'dist-store' : 'dist');
const outDir = resolve(root, 'dist-release');

// Always build the archive from reviewed inputs, even if dist/ holds a development build.
execFileSync(process.execPath, [resolve(root, 'scripts/build.mjs'), '--release', ...(store ? ['--store'] : [])], { cwd: root, stdio: 'inherit' });

const baseFiles = store ? storeFiles : files;
const manifest = releaseManifest(dist, baseFiles);
if (store) validateReader(dist, manifest);
const zipName = `read-for-agent-${store ? 'store' : visible ? 'visible' : 'mv3'}-v${manifest.version}.zip`;
mkdirSync(outDir, { recursive: true });
const stage = mkdtempSync(resolve(outDir, '.mv3-'));
try {
  // Only normalize scratch copies. Do not change a developer's unpacked extension.
  mkdirSync(resolve(stage, 'icons'));
  for (const file of baseFiles) {
    copyFileSync(resolve(dist, file), resolve(stage, file));
  }
  const members = [...baseFiles];
  if (visible) {
    const { addManualSaving } = await import('./visible-chat.mjs');
    members.push(...await addManualSaving(root, stage));
    const stagedManifest = JSON.parse(readFileSync(resolve(stage, 'manifest.json'), 'utf8'));
    validateManifest(stagedManifest, members);
  }
  for (const file of members) {
    const target = resolve(stage, file);
    chmodSync(target, 0o644);
    utimesSync(target, 946684800, 946684800);
  }
  const zipPath = resolve(stage, zipName);
  execFileSync('zip', ['-q', '-X', zipName, ...members], {
    cwd: stage, stdio: 'inherit', env: { ...process.env, TZ: 'UTC', ZIPOPT: '', COPYFILE_DISABLE: '1' },
  });
  const digest = createHash('sha256').update(readFileSync(zipPath)).digest('hex');
  writeFileSync(`${zipPath}.sha256`, `${digest}  ${zipName}\n`, 'utf8');
  renameSync(zipPath, resolve(outDir, zipName));
  renameSync(`${zipPath}.sha256`, resolve(outDir, `${zipName}.sha256`));
  console.log(`Packaged ${zipName} (sha256: ${digest.slice(0, 16)}...) into dist-release/`);
} finally {
  rmSync(stage, { recursive: true, force: true });
}
