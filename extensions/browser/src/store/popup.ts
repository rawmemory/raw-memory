import { pageRef } from '../page_evidence';
import { extractDomain, isDomainBlocked } from '../sanitizer';
import { feedSite } from '../feed_recipe';
import type { ClipSelectionResult, ExtensionSettings, PageLiveStatus } from '../types';

const zh = chrome.i18n.getUILanguage().startsWith('zh');
const t = (cn: string, en: string) => zh ? cn : en;
document.documentElement.lang = zh ? 'zh-CN' : 'en';
const copy: Record<string, string> = {
  headline: t('留住你读过的内容', 'Keep what you read'),
  why: t('开启后，扩展会自动保存普通网页的网址、标题、正文、阅读时长、滚动进度和选中或复制的文字，方便回看。无痕页面不采集。',
    'Revisit pages with their source. Automatically save page URLs, titles, text, time in view, scroll progress and selected or copied text. Incognito is excluded.'),
  where: t('内容发往 Mac 上的 Raw Memory。未送达时暂存在浏览器，连接恢复后补传。默认仅本人在本机可见。',
    'Saved to Raw Memory on your Mac. Unsent items wait in this browser for retry. Private to you by default.'),
  options: t('可选范围', 'Optional'),
  feed: t('记录支持的信息流中读过的帖子及互动', 'Include viewed posts and reactions on supported feeds'),
  links: t('关联通过链接先后打开的网页', 'Connect pages I visit by following links'),
  share: t('普通网页按工作台权限供已授权的助手读取，可能包括云端助手', 'Let authorized agents, including cloud agents, read permitted pages under Workbench rules'),
  permission: t('需要网站权限才能在浏览时保存内容。可随时在此停止并清除待补传内容。', 'Site access lets the reader work as you browse. Stop and clear pending items here at any time.'),
  accept: t('同意并申请网站权限', 'Agree and request site access'),
  decline: t('暂不开启', 'Keep off'),
  damaged: t('设置损坏，已停止采集', 'Reading stopped'),
  resetInfo: t('无法读取原有设置。重置会备份旧配置，清除无法恢复的域名规则和未发送的记录。重置后仍需重新授权。', 'Settings are damaged. Reset backs them up and clears unreadable site rules and unsent items. Reading stays off until you opt in again.'),
  reset: t('备份并重置设置', 'Back up and reset settings'),
  clip: t('保存选中文字', 'Save selection'),
  pin: t('标为重要', 'Mark important'),
  target: t('本机工作台', 'Local Workbench'),
  open: t('打开工作台', 'Open Workbench'),
  retry: t('重试补传', 'Retry delivery'),
  manage: t('管理采集权限', 'Manage access'),
  effect: t('停止采集并移除网站权限，清空未发送的内容。已发出的记录请在工作台管理。', 'Stop collecting, remove site access and clear unsent items. Manage delivered records in Workbench.'),
  stop: t('停止并清空待补传内容', 'Stop and clear pending items'),
  undo: t('撤销剪藏', 'Undo clip'),
  privacy: t('隐私政策', 'Privacy policy'),
};
const el = (id: string) => document.getElementById(id)!;
const check = (id: string) => el(id) as HTMLInputElement;
const emit = (type: string, data: object = {}) => chrome.runtime.sendMessage({ type, ...data });
const tab = async () => (await chrome.tabs.query({ active: true, currentWindow: true }))[0];
for (const node of document.querySelectorAll<HTMLElement>('[data-copy]')) {
  node.textContent = copy[node.dataset.copy!];
}

let seen: chrome.tabs.Tab | undefined;
let last: (Pick<ClipSelectionResult, 'sourceId' | 'activeHubUrl'> & { clipTabId?: number }) | undefined;
let blocked = false;
let connected = '';
let revision = 0;
const failure = () => notice(t('未完成。请检查权限或重新打开扩展。', 'Could not complete. Check site access or reopen the extension.'), last);

function notice(text = '', clip?: typeof last) {
  last = clip;
  el('message').textContent = text;
  el('feedback').hidden = !text;
  el('undo').hidden = !clip?.sourceId;
}

function action(id: string, fn: () => Promise<void>) {
  const button = el(id) as HTMLButtonElement;
  button.onclick = () => {
    button.disabled = true;
    void fn().catch(failure).finally(() => { button.disabled = false; });
  };
}

async function refresh() {
  const version = ++revision;
  const state = await emit('READER_STATE');
  if (version !== revision) return;
  if (typeof state?.enabled !== 'boolean') throw new Error('Reader unavailable');
  const active = state.enabled;
  el('repair').hidden = !state.repair;
  el('welcome').hidden = active || !!state.repair;
  el('active').hidden = !active;
  el('status').textContent = active ? t('已开启', 'On') : t('未开启', 'Off');
  if (!active) { notice(); return; }
  // Keep stop available during a failed health check. Stale controls must
  // never refer to a previously active tab or delivery endpoint.
  seen = undefined;
  connected = '';
  el('block').hidden = el('pin').hidden = el('clip').hidden = true;
  el('retry').hidden = el('queue').hidden = true;
  el('open').textContent = t('重新连接', 'Reconnect');
  el('delivery').textContent = t('检查连接…', 'Checking connection…');
  el('delivery').removeAttribute('data-state');
  const info = await emit('GET_STATUS').catch(() => null);
  if (version !== revision) return;
  if (!info?.settings?.enabled) {
    el('delivery').textContent = t('连接未确认', 'Connection unconfirmed');
    el('domain').textContent = el('snapshot').textContent = el('scope').textContent = '';
    return failure();
  }
  connected = !info.online ? '' : info.activeHubUrl === 'http://127.0.0.1:8741'
    ? 'http://127.0.0.1:8741/' : 'http://127.0.0.1:8765/';
  el('open').textContent = connected ? copy.open : t('重新连接', 'Reconnect');
  const settings: ExtensionSettings = info.settings;
  el('delivery').dataset.state = info.online ? 'online' : 'offline';
  el('delivery').textContent = info.online ? t('已连接', 'Connected') : t('离线', 'Offline');
  const scopes = [settings.readerShare ? t('按工作台权限', 'Workbench access rules') : t('仅本机', 'Private on this Mac')];
  if (settings.trackFeed) scopes.push(t('信息流', 'Feeds'));
  if (settings.trackLinks) scopes.push(t('链接', 'Links'));
  el('scope').textContent = scopes.join(' · ');
  const held = info.heldCount ?? 0;
  const queued = info.queuedCount - held;
  el('queue').textContent = t('待补传 ' + queued + ' 条', queued + ' pending') +
    (held ? t(' · ' + held + ' 条已暂停', ' · ' + held + ' paused') : '') +
    (info.lostCount ? t(' · 队列曾丢弃 ' + info.lostCount + ' 条', ' · ' + info.lostCount + ' dropped') : '');
  el('queue').hidden = !info.queuedCount && !info.lostCount;
  el('retry').hidden = !queued;

  const current = await tab();
  if (version !== revision) return;
  seen = current;
  const url = seen?.url || '';
  const domain = !seen?.incognito && /^https?:\/\//i.test(url) ? extractDomain(url) : '';
  el('domain').textContent = domain || t('等待打开网页', 'Open a web page');
  const detail = el('snapshot');
  detail.textContent = t('此页面未采集', 'This page is excluded.');
  el('pin').classList.remove('primary');
  if (!domain || seen?.id === undefined || isDomainBlocked(url, settings.blockedDomains.filter(d => d !== domain))) return;
  const feed = feedSite(url);
  if (feed && !settings.trackFeed) return;
  blocked = settings.blockedDomains.includes(domain);
  el('block').hidden = false;
  el('block').textContent = blocked ? t('恢复本站', 'Resume this site') : t('暂停本站', 'Pause this site');
  if (blocked) {
    detail.textContent = t('扩展已暂停本站。桌面历史同步独立管理。', 'Paused here. Desktop history sync is separate.');
    return;
  }
  const page: PageLiveStatus | null = await chrome.tabs.sendMessage(seen.id, { type: 'GET_PAGE_STATUS' }).catch(() => null);
  if (version !== revision) return;
  if (!page?.url || pageRef(page.url) !== pageRef(url)) {
    detail.textContent = t('刷新此页后开始记录。', 'Refresh this page to start reading.');
    return;
  }
  if (page.blocked) return;
  const seconds = Math.floor(page.dwellMs / 1000);
  let snapshot = t('正在阅读', 'Reading');
  if (page.spooled) snapshot = t('待补传', 'Queued');
  else if (page.captureStage === 'preview') snapshot = t('已保存预览', 'Preview saved');
  else if (page.captured && page.truncated) snapshot = t('已保存部分内容', 'Partial page saved');
  else if (page.captured && page.contentSource === 'metadata') snapshot = t('已保存页面摘要', 'Page metadata saved');
  else if (page.captured) snapshot = t('已保存正文', 'Page saved');
  const minutes = Math.floor(seconds / 60);
  const elapsed = [minutes && t(minutes + ' 分', minutes + 'm'), seconds % 60 && t(seconds % 60 + ' 秒', seconds % 60 + 's')]
    .filter(Boolean).join(' ');
  detail.textContent = settings.trackReading && seconds > 0 ?
    snapshot + ' · ' + t('前台 ' + elapsed, elapsed + ' in view') : snapshot;
  el('pin').hidden = !!feed;
  el('pin').classList.toggle('primary', !page.hasSelection);
  el('clip').hidden = !page.hasSelection;
}

async function currentTab() {
  const current = await tab();
  if (current?.id === undefined || current.incognito || !current.url ||
      current.id !== seen?.id || current.url !== seen?.url) throw new Error('Page changed');
  return current;
}

async function capture(clip: boolean) {
  const current = await currentTab();
  const result: ClipSelectionResult | null = await chrome.tabs.sendMessage(current.id!, {
    type: clip ? 'CLIP_SELECTION' : 'CAPTURE_NOW', pageUrl: current.url,
  }).catch(() => null);
  if (typeof result?.ok !== 'boolean' ||
      (clip && result.ok && (typeof result.sourceId !== 'string' || !result.sourceId.trim()))) {
    const previous = last ? t('撤销仅适用于上次剪藏。', ' Undo applies to the previous clip.') : '';
    return notice(t('无法确认保存，请在工作台核对。', 'Save unconfirmed. Check Workbench.') + previous, last);
  }
  if (!result.ok) return notice(t('未保存，请刷新网页或重新选择文字。', 'Could not save. Refresh or select text again.'), last);
  notice(result.spooled ? t('已暂存，等待补传', 'Waiting for delivery') : t('已保存', 'Saved'),
    clip ? { sourceId: result.sourceId, activeHubUrl: result.activeHubUrl, clipTabId: current.id } : last);
  await refresh();
}

action('accept', async () => {
  const result = await emit('READER_ENABLE', {
    feed: check('feed').checked, links: check('links').checked, share: check('share').checked,
  });
  if (result?.reason === 'permission_denied') {
    return notice(t('未授予网站权限，采集仍关闭。', 'Access declined. Reading is still off.'));
  }
  if (!result?.ok) return failure();
  notice();
  await refresh();
});
action('reset', async () => {
  if (!(await emit('READER_REPAIR'))?.ok) return failure();
  notice();
  await refresh();
});
action('decline', async () => window.close());
action('pin', () => capture(false));
action('clip', () => capture(true));
action('undo', async () => {
  if (!last?.sourceId) return failure();
  const clip = last;
  const result = await emit('REVOKE_EVENT', clip).catch(() => null);
  if (last !== clip) return;
  if (result?.error === 'permission_denied' || result?.error === 'forbidden') {
    return notice(t('未确认撤销，请在工作台核对并删除。', 'Undo unconfirmed. Check Workbench and delete the clip there if present.'));
  }
  if (!result?.ok) return notice(t('未确认撤销，请重试。', 'Undo unconfirmed. Please retry.'), clip);
  notice(result.removedFromSpool && !result.revokedOnHub ?
    t('已从待补传队列移除', 'Removed from pending items') : t('已撤销', 'Undone'));
  await refresh();
});
action('block', async () => {
  const current = await currentTab();
  if (!(await emit('BLOCK_DOMAIN', { domain: extractDomain(current.url!), unblock: blocked }))?.ok) return failure();
  notice(last ? t('上次剪藏', 'Last selection') : '', last);
  await refresh();
});
action('retry', async () => {
  const result = await emit('FLUSH_SPOOL');
  await refresh();
  if (el('active').hidden) return;
  if (typeof result?.remaining !== 'number') return notice(t('补传未确认，请重试。', 'Retry unconfirmed.'), last);
  notice(result.remaining ? t('仍有记录等待补传。', 'Some items are still pending.') :
    t('当前没有待补传记录。', 'No pending items.'), last);
});
action('open', async () => {
  if (connected) await chrome.tabs.create({ url: connected });
  else await refresh();
});
action('stop', async () => {
  if (!(await emit('READER_DISABLE'))?.ok) return failure();
  for (const id of ['feed', 'links', 'share']) check(id).checked = false;
  notice();
  await refresh();
});
void refresh().catch(failure);
