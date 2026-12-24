import { createHash } from 'node:crypto';
import { execFileSync } from 'node:child_process';
import {
  chmodSync, copyFileSync, mkdirSync, mkdtempSync, readFileSync, renameSync, rmSync,
  utimesSync, writeFileSync,
} from 'node:fs';
import { resolve } from 'node:path';
import { files, releaseManifest, validateReader } from './release_manifest.mjs';

const root = resolve(import.meta.dirname, '..');
const store = process.argv.includes('--store');
const dist = resolve(root, store ? 'dist-store' : 'dist');
const outDir = resolve(root, 'dist-release');

// Always build the archive from reviewed inputs, even if dist/ holds a development build.
execFileSync(process.execPath, [resolve(root, 'scripts/build.mjs'), '--release', ...(store ? ['--store'] : [])], { cwd: root, stdio: 'inherit' });

const manifest = releaseManifest(dist);
if (store) validateReader(dist, manifest);
const zipName = `read-for-agent-${store ? 'store' : 'mv3'}-v${manifest.version}.zip`;
mkdirSync(outDir, { recursive: true });
const stage = mkdtempSync(resolve(outDir, '.mv3-'));
try {
  // Only normalize scratch copies. Do not change a developer's unpacked extension.
  mkdirSync(resolve(stage, 'icons'));
  for (const file of files) {
    const target = resolve(stage, file);
    copyFileSync(resolve(dist, file), target);
    chmodSync(target, 0o644);
    utimesSync(target, 946684800, 946684800);
  }
  const zipPath = resolve(stage, zipName);
  execFileSync('zip', ['-q', '-X', zipName, ...files], {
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
