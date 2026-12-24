import { feedAllowed, feedProfiles, feedSite } from './feed_recipe';
import { BROWSER_LABELS, pageRef } from './page_evidence';
import { extractDomain, isDomainBlocked } from './sanitizer';
import type { ClipPrivacySetting, ClipSelectionResult, ExtensionSettings, PageLiveStatus } from './types';

const el = (id: string) => document.getElementById(id)!;
const input = (id: string) => el(id) as HTMLInputElement;
const select = (id: string) => el(id) as HTMLSelectElement;
const button = (id: string) => el(id) as HTMLButtonElement;
const vault = () => el('vaultSection') as HTMLDetailsElement;
const switches = ['enabled', 'trackReading', 'trackLinks', 'trackObjects', 'trackFeed', 'recordActivity', 'sidebarEnabled'] as const;
const toggle = (key: typeof switches[number]) => input(key === 'sidebarEnabled' ? 'sidebar' : key);

let settings: ExtensionSettings;
let workbench = '';
let currentTab: chrome.tabs.Tab | undefined;
let domain = '';
let pinStatus: 'none' | 'marked' | 'queued' = 'none';
let lastClip: (Pick<ClipSelectionResult, 'sourceId' | 'activeHubUrl'> & { clipTabId?: number }) | undefined;

function feedback(text = '', clip?: typeof lastClip) {
  lastClip = clip;
  el('feedback').textContent = text;
  el('receipt').hidden = !text;
  el('undoClipBtn').hidden = !clip?.sourceId;
}

function showNote(visible: boolean) {
  el('noteBox').hidden = !visible;
  el('noteBtn').setAttribute('aria-expanded', String(visible));
  if (visible) input('pinNote').focus();
}

function duration(ms: number) {
  const s = Math.max(0, Math.floor(ms / 1000));
  const m = Math.floor(s / 60);
  return [m && m + ' 分', (s % 60 || !m) && s % 60 + ' 秒'].filter(Boolean).join(' ');
}

function snapshotLabel(page: PageLiveStatus, feed: boolean) {
  if (feed) return '信息流采集已开启';
  if (page.spooled) return '网页待补传';
  if (page.captureStage === 'preview') return '已保存正文片段';
  if (page.captured) {
    if (page.truncated) return '已保存部分内容';
    if (page.contentSource === 'metadata') return '已保存页面摘要';
    return '已保存网页';
  }
  if (page.lastSkipReason === 'content_too_short') return '等待网页正文';
  return '自动采集已开启';
}

function showBlockAction(blocked: boolean) {
  const btn = button('blockDomainBtn');
  btn.hidden = false;
  btn.disabled = false;
  const label = blocked ? '恢复本站扩展采集' : '暂停本站扩展采集';
  btn.setAttribute('aria-label', label);
  el('blockLabel').textContent = label;
}

// The popup describes only what this extension can confirm. A saved snapshot
// and the time the page was in front are independent of video playback.
async function showPage(tab?: chrome.tabs.Tab) {
  if (tab?.id !== currentTab?.id || tab?.url !== currentTab?.url) {
    pinStatus = 'none';
    input('pinNote').value = '';
    showNote(false);
  }
  currentTab = tab;
  const url = tab?.url || '';
  const web = !tab?.incognito && /^https?:\/\//i.test(url) && tab?.id !== undefined;
  domain = web ? extractDomain(url) : '';
  el('curDomain').title = domain;
  el('curDomain').textContent = tab?.incognito ? '无痕窗口' : domain || '浏览器页面';
  const pin = button('captureBtn');
  const block = button('blockDomainBtn');
  pin.hidden = pin.disabled = block.hidden = block.disabled = true;
  el('noteBtn').hidden = el('selectionClipBox').hidden = el('noteBox').hidden = true;
  el('selectionPreview').textContent = '';
  el('diagnostics').textContent = '';
  const meta = el('pageMeta');
  if (!domain || !tab || tab.id === undefined) {
    meta.textContent = tab?.incognito ? '不采集无痕页面' : '此页面不支持采集';
    return;
  }
  if (!settings.enabled) {
    meta.textContent = '扩展采集已暂停，可在设置中开启';
    return;
  }
  const site = feedSite(url);
  const userBlocked = settings.blockedDomains.includes(domain);
  const otherRules = settings.blockedDomains.filter(d => d !== domain);
  if (isDomainBlocked(url, otherRules) || (site && !feedAllowed(url, site))) {
    meta.textContent = '根据隐私规则，此页面不采集';
    return;
  }
  if (site && !settings.trackFeed) {
    meta.textContent = '信息流采集已关闭';
    return;
  }
  if (userBlocked) {
    meta.textContent = '本站扩展采集已暂停，桌面历史同步不受影响';
    showBlockAction(true);
    return;
  }
  const page: PageLiveStatus | null = await chrome.tabs.sendMessage(tab.id, {
    type: 'GET_PAGE_STATUS',
  }).catch(() => null);
  if (!page?.url || pageRef(page.url) !== pageRef(url)) {
    meta.textContent = '未连接到此页，可刷新网页后重试';
    showBlockAction(false);
    return;
  }
  if (page.blocked) {
    meta.textContent = '扩展未采集此页';
    return;
  }
  showBlockAction(false);
  const elapsed = settings.trackReading && page.dwellMs >= 1000 ? ' · 前台 ' + duration(page.dwellMs) : '';
  meta.textContent = snapshotLabel(page, !!site) + elapsed;
  el('diagnostics').textContent = [
    page.contentSource && page.contentSource !== 'none' && page.contentSource,
    page.lastExtractor, page.lastWordCount && '提取量约 ' + page.lastWordCount + ' 字词',
    page.scrollable && '最深滚动 ' + Math.round(page.scrollDepth * 100) + '%',
    '摘录 ' + page.excerptCount, '复制 ' + (page.copyCount ?? 0), '关联 ' + page.relatedCount,
    settings.recordActivity && '活动 ' + (page.operationCount ?? 0),
  ].filter(Boolean).join(' · ');

  // Scoped feeds permit clips of individual selections but never a whole-page Pin.
  pin.hidden = !!site;
  const marked = pinStatus !== 'none';
  pin.disabled = !!site || marked;
  pin.classList.toggle('marked', marked);
  el('pinLabel').textContent = pinStatus === 'queued' ? '标记待补传' : marked ? '已标为重要' : '标为重要';
  el('noteBtn').hidden = pin.disabled && !page.hasSelection;
  showNote(!el('noteBtn').hidden && !!input('pinNote').value);
  if (page.hasSelection) {
    el('selectionPreview').textContent = page.selectionPreview || '';
    el('selectionClipBox').hidden = false;
  }
}

function showQueue(queued: number, lost: number) {
  const notice = el('queueNotice');
  notice.hidden = !queued && !lost;
  notice.toggleAttribute('data-lost', lost > 0);
  notice.textContent = [
    queued && queued + ' 条记录待补传',
    lost && '队列曾超限，累计丢弃 ' + lost + ' 条',
  ].filter(Boolean).join(' · ');
  el('spool').textContent = '待补传 ' + queued + ' 条 · 已屏蔽 ' + settings.blockedDomains.length + ' 个域名';
  button('flushBtn').disabled = !queued;
}

async function refresh() {
  const status = el('status');
  try {
    const [res, [tab]] = await Promise.all([
      chrome.runtime.sendMessage({ type: 'GET_STATUS' }),
      chrome.tabs.query({ active: true, currentWindow: true }),
    ]);
    if (!res?.settings) throw new Error('status unavailable');
    settings = res.settings;
    workbench = String(res.activeHubUrl || settings.hubUrl).replace(/\/+$/, '');
    status.textContent = res.online ? '本机在线' : '本机离线';
    status.dataset.state = res.online ? 'online' : 'offline';
    button('openBtn').disabled = !res.online;
    showQueue(res.queuedCount ?? 0, res.lostCount ?? 0);
    await showPage(tab);
    button('settingsBtn').disabled = false;
  } catch {
    status.textContent = '连接异常';
    status.dataset.state = 'error';
    el('pageMeta').textContent = '无法确认采集状态，请重新打开扩展';
    for (const id of ['openBtn', 'captureBtn', 'blockDomainBtn', 'clipSelectionBtn', 'settingsBtn']) {
      button(id).disabled = true;
    }
  }
}

function renderSettings() {
  for (const key of switches) toggle(key).checked = settings[key] === true;
  el('feedSettings').hidden = !feedProfiles.length;
  el('feedSites').textContent = '仅适用于 ' + feedProfiles.map(p => p.hosts[0]).join('、') + ' 的指定页面。';
  const browser = select('browserLabel');
  if (browser.options.length === 1) {
    for (const name of BROWSER_LABELS) browser.add(new Option(name, name));
  }
  browser.value = settings.browserLabel || '';
  const dwell = select('minDwell');
  const value = String(settings.minDwellMs);
  if (!Array.from(dwell.options).some(o => o.value === value)) {
    dwell.add(new Option(settings.minDwellMs / 1000 + ' 秒', value));
  }
  dwell.value = value;
  select('clipPrivacyTier').value = settings.clipPrivacyTier || 'auto';
  input('hubUrl').value = settings.hubUrl;
  input('ownerToken').placeholder = settings.ownerToken ? '已设置，留空保留' : '本机默认免填';
  el('clearTokenRow').hidden = !settings.ownerToken;
  input('clearToken').checked = false;
}

function switchView(editing: boolean) {
  feedback();
  for (const detail of document.querySelectorAll('details')) detail.open = false;
  input('blindGrantToken').value = input('ownerToken').value = '';
  if (editing) renderSettings();
  el('overview').hidden = editing;
  el('settingsView').hidden = !editing;
  document.querySelector('.settings-scroll')!.scrollTop = 0;
  button(editing ? 'backBtn' : 'settingsBtn').focus();
}

async function saveSettings() {
  const patch: Partial<ExtensionSettings> = {};
  for (const key of switches) {
    if (key === 'trackFeed' && !feedProfiles.length) continue;
    if (toggle(key).checked !== settings[key]) patch[key] = toggle(key).checked;
  }
  const hubUrl = input('hubUrl').value.trim();
  if (hubUrl !== settings.hubUrl) {
    if (!/^http:\/\/(localhost|127\.0\.0\.1)(:\d{1,5})?\/?$/i.test(hubUrl) || !URL.canParse(hubUrl)) {
      feedback('请输入有效的本机服务地址');
      return;
    }
    patch.hubUrl = hubUrl;
  }
  const token = input('ownerToken').value.trim();
  if (token) patch.ownerToken = token;
  else if (input('clearToken').checked) patch.ownerToken = '';
  const minDwellMs = Number(select('minDwell').value);
  if (minDwellMs !== settings.minDwellMs) patch.minDwellMs = minDwellMs;
  const tier = select('clipPrivacyTier').value as ClipPrivacySetting;
  if (tier !== settings.clipPrivacyTier) patch.clipPrivacyTier = tier;
  const browser = select('browserLabel');
  if (browser.selectedIndex >= 0 && browser.value !== settings.browserLabel) patch.browserLabel = browser.value;

  if (Object.keys(patch).length) {
    const result = await chrome.runtime.sendMessage({ type: 'SAVE_CONFIG', patch });
    if (!result?.settings) return feedback('设置未保存，请重试');
  }
  switchView(false);
  feedback('设置已保存');
  await refresh();
}

async function refreshVault() {
  const pair = button('pairVaultBtn');
  const fill = button('pullFillBtn');
  const badge = el('vaultPairBadge');
  pair.disabled = fill.disabled = true;
  badge.textContent = '检查绑定状态…';
  const state = await chrome.runtime.sendMessage({ type: 'VAULT_PAIR_STATUS' }).catch(() => null);
  if (!state?.online && !state?.pending) {
    badge.textContent = '未连接到本机 Vault';
    return;
  }
  pair.hidden = !!state.paired;
  pair.disabled = !!state.paired;
  fill.disabled = !state.paired || !domain;
  badge.textContent = state.paired ? '已绑定' : state.pending ? '等待确认' : '尚未绑定';
  pair.textContent = state.pending ? '去确认绑定' : '绑定自动填表';
}

// Guard user-initiated actions against navigation while the popup was open.
async function activeTab() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (domain && tab?.id !== undefined && !tab.incognito &&
      tab.id === currentTab?.id && tab.url === currentTab.url) return tab;
  feedback('当前页面已改变，请重新打开扩展');
}

async function capture(clip: boolean) {
  const tab = await activeTab();
  if (tab?.id === undefined) return;
  const note = input('pinNote');
  const res: ClipSelectionResult | null = await chrome.tabs.sendMessage(tab.id, {
    type: clip ? 'CLIP_SELECTION' : 'CAPTURE_NOW', pageUrl: tab.url, note: el('noteBox').hidden ? '' : note.value.trim(),
  }).catch(() => null);
  if (!res?.ok || (clip && !res.sourceId)) {
    return feedback(res?.reason === 'content_too_short' ? '未找到正文，可选中文字后剪藏' :
      clip ? '剪藏失败，请重新选择文字' : '未能标记，请刷新网页后重试');
  }
  note.value = '';
  showNote(false);
  if (clip) {
    feedback(res.spooled ? '已暂存，待补传' : '已剪藏选中文字',
      { sourceId: res.sourceId, activeHubUrl: res.activeHubUrl, clipTabId: tab.id });
  } else {
    pinStatus = res.spooled ? 'queued' : 'marked';
    feedback();
  }
  await refresh();
}

async function changeDomain() {
  if (!await activeTab()) return;
  const unblock = settings.blockedDomains.includes(domain);
  const result = await chrome.runtime.sendMessage({ type: 'BLOCK_DOMAIN', domain, unblock });
  if (!result?.ok) return feedback('未能更改本站设置，请重试');
  input('pinNote').value = '';
  feedback(unblock ? '已恢复本站扩展采集' : '');
  await refresh();
}

async function fillVault(manual: boolean) {
  const tab = await activeTab();
  if (tab?.id === undefined) return;
  const field = input('blindGrantToken');
  const grantToken = field.value.trim();
  if (manual && !grantToken) return feedback('请先填写一次性令牌');
  const res = await chrome.runtime.sendMessage(manual
    ? { type: 'VAULT_BLIND_FILL', grantToken, tabId: tab.id }
    : { type: 'VAULT_POLL_PENDING_FILL', tabId: tab.id });
  if (!res?.ok) return feedback('未能填表，请检查授权与当前网站');
  if (!manual && !res.hasPending) return feedback('本站暂无待填授权');
  field.value = '';
  const count = res.filledFields?.length || 0;
  feedback(count ? '已填写 ' + count + ' 个字段' : '未找到匹配的输入框');
}

function action(id: string, run: () => Promise<void>) {
  const btn = button(id);
  btn.addEventListener('click', async () => {
    if (btn.dataset.busy) return;
    btn.dataset.busy = '1';
    try {
      await run();
    } catch {
      feedback('操作未完成，请重新打开扩展后重试');
    } finally {
      delete btn.dataset.busy;
    }
  });
}

document.addEventListener('DOMContentLoaded', () => {
  void refresh();
  button('settingsBtn').addEventListener('click', () => switchView(true));
  button('backBtn').addEventListener('click', () => switchView(false));
  button('noteBtn').addEventListener('click', () => {
    if (!el('noteBox').hidden) input('pinNote').value = '';
    showNote(el('noteBox').hidden);
  });
  for (const detail of document.querySelectorAll('details')) {
    detail.addEventListener('toggle', () => {
      if (detail.open) detail.scrollIntoView?.({ block: 'nearest' });
    });
  }
  for (const port of [8741, 8765]) {
    button('preset' + port).addEventListener('click', () => {
      input('hubUrl').value = 'http://127.0.0.1:' + port;
    });
  }
  action('openBtn', async () => {
    await chrome.tabs.create({ url: workbench + '/#channels/browser' });
  });
  action('saveBtn', saveSettings);
  action('blockDomainBtn', changeDomain);
  action('captureBtn', () => capture(false));
  action('clipSelectionBtn', () => capture(true));
  action('undoClipBtn', async () => {
    if (!lastClip?.sourceId) return;
    const res = await chrome.runtime.sendMessage({ type: 'REVOKE_EVENT', ...lastClip }).catch(() => null);
    const success = res?.removedFromSpool && !res?.revokedOnHub ? '已从待补传队列移除' : '已撤销剪藏';
    feedback(res?.ok ? success : '未能撤销，请重试', res?.ok ? undefined : lastClip);
    if (res?.ok) await refresh();
  });
  action('flushBtn', async () => {
    const res = await chrome.runtime.sendMessage({ type: 'FLUSH_SPOOL' });
    if (typeof res?.sent !== 'number') return feedback('补传失败，请检查本机连接');
    feedback('已补传 ' + res.sent + ' 条，剩余 ' + res.remaining + ' 条');
    await refresh();
  });
  vault().addEventListener('toggle', () => {
    if (vault().open) void refreshVault();
    else input('blindGrantToken').value = '';
  });
  action('pairVaultBtn', async () => {
    const result = await chrome.runtime.sendMessage({ type: 'VAULT_PAIR_START' });
    if (!result?.ok) return feedback('未能发起授权，请检查本机连接');
    feedback(result.alreadyPaired ? '已绑定自动填表' : '请在 Raw Memory 中确认授权自动填表');
    await refreshVault();
  });
  action('pullFillBtn', () => fillVault(false));
  action('blindFillBtn', () => fillVault(true));
}, { once: true });
