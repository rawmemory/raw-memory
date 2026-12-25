import { current, READ, same, SETTINGS, type Target } from './gate';
import type { AiPage } from './sites';

interface View {
  documentKey: string;
  page: AiPage;
}

type Result = View | { error: 'pending' | 'unavailable' } | null;

async function fingerprint(view: View): Promise<string> {
  const bytes = new TextEncoder().encode(JSON.stringify(view));
  return Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', bytes))).join('.');
}

function save(target: Target, page: AiPage) {
  const { provider, session, title, turns } = page;
  const snapshot = {
    schema: 'visible-chat-v1', host: new URL(target.url).hostname, provider, session, title,
    observed_at: Date.now(), turns,
  };
  const anchor = document.createElement('a');
  anchor.download = 'visible-chat.json';
  const url = URL.createObjectURL(new Blob([JSON.stringify(snapshot)], { type: 'application/json' }));
  anchor.href = url;
  try {
    anchor.click();
  } finally {
    window.setTimeout(() => URL.revokeObjectURL(url), 60_000);
  }
}

// No message text or IDs in the popup DOM. Keep only a digest between clicks,
// so a new tab, replacement document or changed answer cancels the export.
const box = document.getElementById('visibleChat')!;
const status = document.getElementById('visibleStatus')!;
const button = document.getElementById('visibleRead') as HTMLButtonElement;
const cancel = document.getElementById('visibleCancel') as HTMLButtonElement;
const confirm = document.getElementById('visibleSave') as HTMLButtonElement;
const intro = '对话页不自动采集。可手动保存已加载的文字。';
let active: Target | null = null;
let pending = '';
let expires = 0;
const PREVIEW_MS = 120_000;
let generation = 0;

function reset(note = intro) {
  status.textContent = note;
  pending = '';
  expires = 0;
  button.hidden = false;
  confirm.hidden = true;
  cancel.hidden = true;
}

async function refresh() {
  const version = ++generation;
  active = null;
  box.hidden = true;
  reset();
  const tab = await current().catch(() => null);
  if (version !== generation || !tab) return;
  active = tab;
  button.disabled = confirm.disabled = cancel.disabled = false;
  box.hidden = false;
}

async function act(saving: boolean) {
  const trigger = saving ? confirm : button;
  if (!active || box.hidden || trigger.hidden || trigger.disabled || !!pending !== saving) return;
  const target = active;
  const version = ++generation;
  const changed = '页面或设置已变化，未保存。请重新预览。';
  const valid = () => version === generation && !document.hidden && document.hasFocus();
  const check = async () => {
    const now = await current();
    if (version !== generation) return false;
    if (!now || !same(target, now) || !valid()) {
      // Drop the old digest. A retry must preview the current tab from
      // scratch, and must never save the replacement on this click.
      active = now;
      box.hidden = !now;
      reset(changed);
      return false;
    }
    if (saving && performance.now() >= expires) {
      reset('预览已过期，未保存。请重新预览。');
      return false;
    }
    return true;
  };
  button.disabled = true;
  confirm.disabled = cancel.disabled = true;
  try {
    if (!await check()) return;
    const view: Result = await chrome.tabs.sendMessage(target.id, { type: READ, url: target.url }, { frameId: 0 });
    if (!valid()) return;
    if (!view || 'error' in view) {
      reset(view?.error === 'pending' ? '回复仍在生成。请稍后再试。' : '未识别到可以保存的对话。可改用官方导出。');
      return;
    }
    const digest = await fingerprint(view);
    if (!await check()) return;
    if (saving) {
      if (pending !== digest) { reset(changed); return; }
      save(target, view.page);
      reset('已请求下载。请检查下载记录，再到工作台的「AI 对话」中选择文件。');
      return;
    }
    const { turns, incomplete } = view.page;
    pending = digest;
    expires = performance.now() + PREVIEW_MS;
    const attachments = turns.reduce((n, t) => n + (t.attachments || 0), 0);
    const gaps = attachments ? '不含 ' + attachments + ' 个附件。' : incomplete ? '可能有缺失。' : '';
    status.textContent = '本页识别到 ' + turns.length + ' 条消息，仅保存文字。' + gaps +
      '文件是明文，可能含私人信息。请避开云同步目录。';
    button.hidden = true;
    confirm.hidden = false;
    cancel.hidden = false;
  } catch {
    if (version === generation) reset('无法读取当前页，未保存。请刷新页面后重试。');
  } finally {
    if (version === generation) {
      button.disabled = confirm.disabled = cancel.disabled = false;
      if (valid()) (pending ? status : button).focus();
    }
  }
}

button.addEventListener('click', event => {
  if (event.isTrusted && event.detail < 2) void act(false);
});
confirm.addEventListener('click', event => {
  if (event.isTrusted && event.detail < 2) void act(true);
});
cancel.addEventListener('click', event => {
  if (event.isTrusted && !cancel.disabled && !cancel.hidden) { reset(); button.focus(); }
});
window.addEventListener('pagehide', () => { generation++; active = null; reset(); });
document.addEventListener('visibilitychange', () => {
  if (document.hidden) { generation++; active = null; reset(); box.hidden = true; }
  else void refresh();
});
chrome.storage.onChanged.addListener((changes, area) => {
  if (area === 'local' && SETTINGS in changes) void refresh();
});
void refresh();
