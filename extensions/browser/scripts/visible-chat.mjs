import { readFileSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { build } from 'esbuild';

// Stage only. Neither unpacked desktop builds nor store packages include
// this additional consent flow or its content script.
export async function addManualSaving(root, stage) {
  const src = resolve(root, 'src/visible-chat');
  const read = file => readFileSync(resolve(stage, file), 'utf8');
  const write = (file, data) => writeFileSync(resolve(stage, file), data);
  const manifest = JSON.parse(read('manifest.json'));
  const hosts = Object.values(JSON.parse(readFileSync(resolve(src, 'hosts.json'), 'utf8'))).flat();
  const scripts = manifest.content_scripts;
  const hasExpectedScripts = Array.isArray(scripts) &&
    (scripts.length === 1 || (scripts.length === 2 &&
      scripts[1]?.js?.length === 1 && scripts[1].js[0] === 'ai_metadata_main.js' && scripts[1].world === 'MAIN')) &&
    scripts[0]?.matches?.includes('https://*/*');
  if (!hasExpectedScripts
    || manifest.externally_connectable || manifest.optional_host_permissions
    || !hosts.length || hosts.some(h => !/^[a-z0-9.-]+\.[a-z]+$/.test(h))) {
    throw new Error('Review desktop origins for manual saving');
  }
  manifest.name = 'Read for Agent · 手动保存版';
  manifest.description = '保留桌面版的网页阅读功能。在支持的对话页，可预览条数并手动下载本页已加载的文字。仅限本机导入。';
  manifest.incognito = 'not_allowed';
  manifest.content_scripts.push({
    matches: hosts.map(host => 'https://' + host + '/*'),
    js: ['visible-content.js'], run_at: 'document_idle',
  });
  write('manifest.json', JSON.stringify(manifest, null, 2) + '\n');

  const html = read('popup.html');
  const meta = /<p id="pageMeta"[^>]+>[^<]*<\/p>/;
  if (!meta.test(html) || !html.includes('</head>')) throw new Error('Review manual save location');
  write('popup.html', html.replace('</head>', '<script type="module" src="visible-popup.js"></script>\n  </head>')
    .replace(meta, `$&
        <div id="visibleChat" hidden>
          <p id="visibleStatus" tabindex="-1" role="status" aria-live="polite"></p>
          <div class="actions">
            <button id="visibleCancel" hidden>取消</button>
            <button id="visibleRead" aria-describedby="visibleStatus">预览本页对话</button>
            <button id="visibleSave" class="filled" aria-describedby="visibleStatus" hidden>保存 JSON</button>
          </div>
        </div>`));
  write('popup.css', read('popup.css') + `
#pageMeta:has(+ #visibleChat:not([hidden])) { display: none; }
#visibleChat { margin-top: 5px; }
#visibleChat:not([hidden]) ~ .actions { margin-top: 8px; }
#visibleChat:not([hidden]) ~ .actions:has(#openBtn:disabled) { display: none; }
`);

  await build({
    entryPoints: { 'visible-content': resolve(src, 'content.ts'), 'visible-popup': resolve(src, 'popup.ts') },
    define: { __READER_STORE__: 'false', __BROWSER_FEED_PROFILES__: '[]' },
    outdir: stage, bundle: true, minify: true, format: 'iife', target: 'chrome120',
  });
  return ['visible-content.js', 'visible-popup.js'];
}
