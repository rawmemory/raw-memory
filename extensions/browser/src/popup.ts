import { aiSession, aiSite } from './ai_routes';
import { backfillSite } from './ai_backfill';
import { isHistoryStart } from './ai_history';
import { bindHistoryPanel } from './history_panel';
import { feedAllowed, feedProfiles, feedSite } from './feed_recipe';
import { BROWSER_LABELS, pageRef } from './page_evidence';
import { extractDomain, isAiDomainBlocked, isDomainBlocked } from './sanitizer';
import { DEFAULT_SETTINGS, isLocalHubUrl, type ClipSelectionResult, type ExtensionSettings, type PageLiveStatus } from './types';

const el = (id: string) => document.getElementById(id)!;
const input = (id: string) => el(id) as HTMLInputElement;
const select = (id: string) => el(id) as HTMLSelectElement;
const button = (id: string) => el(id) as HTMLButtonElement;
const vault = () => el('vaultSection') as HTMLDetailsElement;
const aiSiteInputs = () => [...document.querySelectorAll<HTMLInputElement>('#aiSites input')];
const switches = ['enabled', 'trackReading', 'trackLinks', 'trackObjects', 'trackFeed', 'recordActivity', 'sidebarEnabled', 'aiImages'] as const;
const toggle = (key: typeof switches[number]) => input(key === 'sidebarEnabled' ? 'sidebar' : key);

let settings: ExtensionSettings;
let workbench = '';
let refreshVersion = 0;
let currentTab: chrome.tabs.Tab | undefined;
let domain = '';
let pinStatus: 'none' | 'marked' | 'queued' | 'unconfirmed' = 'none';
let lastClip: (Pick<ClipSelectionResult, 'sourceId' | 'activeHubUrl' | 'spooled'> &
  { clipTabId: number; pageUrl?: string }) | undefined;

function matchesPage(tab?: chrome.tabs.Tab) {
  return tab?.id !== undefined && !tab.incognito && !tab.pendingUrl && tab.id === currentTab?.id && tab.url === currentTab.url;
}

function followAction(from: string, to: string) {
  if (!el('overview').hidden && (document.activeElement === document.body || document.activeElement === el(from))) {
    button(to).focus();
  }
}

function feedback(text = '') {
  el('feedback').textContent = text;
  el('receipt').hidden = !text;
}

// An unrelated action or a round trip to settings must not remove Undo.
function clipReceipt(text = '', clip?: typeof lastClip) {
  lastClip = clip;
  el('clipFeedback').textContent = text;
  el('clipReceipt').hidden = el('undoClipBtn').hidden = !clip?.sourceId;
}

function showNote(visible: boolean, focus = false) {
  el('noteBox').hidden = !visible;
  const label = visible ? '取消批注' : '添加批注';
  el('noteBtn').setAttribute('aria-expanded', String(visible));
  el('noteBtn').setAttribute('aria-label', label);
  el('noteBtn').title = label;
  el('noteLabel').textContent = visible ? '取消批注' : '批注';
  if (visible && focus) input('pinNote').focus();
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

const aiLabels = {
  waiting: '等待对话内容稳定',
  saved: '本机已确认收到对话批次',
  queued: '对话待补传到本机',
  error: '对话保存失败，请检查对话接入',
  disabled: '对话采集未启用',
  paused: '本机暂停采集，本次对话未写入',
  excluded: '此页不采集对话',
};
type AiStatus = { state: keyof typeof aiLabels; count: number };

const aiReceiverLabels = {
  ready: '扩展已配对，接收端就绪',
  approval: '尚未授权此扩展，请先配对',
  disabled: '工作台已关闭 AI 对话，请在渠道设置中开启',
  paused: '工作台已暂停采集，请检查隐私设置',
  unsupported: '此地址不支持 AI 对话，请检查本机地址和工作台版本',
  unavailable: '接收端暂不可用，请检查工作台配对设置',
  offline: '无法连接工作台，请检查本机地址和服务',
  off: '扩展采集已暂停',
  unknown: '无法确认接收状态，请重新检查',
};

let receiverCheck = 0;
async function checkAiReceiver() {
  const version = refreshVersion;
  const check = ++receiverCheck;
  const base = settings.hubUrl;
  const hint = el('aiReceiverHint');
  const status = el('aiReceiverStatus');
  hint.textContent = status.textContent = '正在检查 AI 对话接收端…';
  const result = await chrome.runtime.sendMessage({ type: 'CHECK_AI_CONNECTION' }).catch(() => null);
  if (version !== refreshVersion || check !== receiverCheck) return;
  const state: keyof typeof aiReceiverLabels = result?.base === base &&
    typeof result.state === 'string' && Object.hasOwn(aiReceiverLabels, result.state) ? result.state : 'unknown';
  const message = aiReceiverLabels[state];
  hint.textContent = message;
  status.textContent = base + ' · ' + message;
  hint.toggleAttribute('data-issue', state !== 'ready');
  status.toggleAttribute('data-issue', state !== 'ready');
}

async function showAiPage(tabId: number, url: string, provider: string, version: number) {
  el('aiSettingsBtn').hidden = false;
  el('historyBtn').hidden = !isHistoryStart(url) && !backfillSite(url);
  const meta = el('pageMeta');
  const session = aiSession(url);
  if (!session) {
    meta.textContent = aiLabels.excluded;
    return;
  }
  el('aiReceiverHint').hidden = false;
  void checkAiReceiver();
  if (!settings.aiSites?.includes(provider)) {
    meta.textContent = '本站对话采集已关闭';
    return;
  }
  const page: { url: string; aiStatus?: AiStatus } | null =
    await chrome.tabs.sendMessage(tabId, { type: 'GET_PAGE_STATUS' }).catch(() => null);
  if (version !== refreshVersion) return;
  const ai = page?.aiStatus;
  if (!ai || !page?.url || aiSite(page.url) !== provider || aiSession(page.url) !== session) {
    meta.textContent = '未连接到此对话，可刷新网页后重试';
    return;
  }
  // The counter covers detected messages, including those still streaming.
  const label = ai.state === 'queued' && queueDrained ? '当前无待补传批次，请在工作台核对本页记录' : aiLabels[ai.state];
  meta.textContent = label + (ai.count > 0 ? ' · 页面可见 ' + ai.count + ' 条' : '');
}

// The popup describes only what this extension can confirm. A saved snapshot
// and the time the page was in front are independent of video playback.
async function showPage(tab?: chrome.tabs.Tab, version = refreshVersion) {
  if (tab?.id !== currentTab?.id || tab?.url !== currentTab?.url) {
    pinStatus = 'none';
    if (lastClip) clipReceipt('上次剪藏', lastClip);
    input('pinNote').value = '';
    showNote(false);
  }
  currentTab = tab ? { ...tab } : undefined;
  const url = tab?.url || '';
  const web = !tab?.incognito && /^https?:\/\//i.test(url) && tab?.id !== undefined;
  domain = web ? extractDomain(url) : '';
  el('curDomain').title = domain;
  // Keep the suffix visible under ellipsis without reordering numeric labels.
  const name = document.createElement('bdi');
  name.dir = 'ltr';
  name.textContent = tab?.incognito ? '无痕窗口' : domain || '浏览器页面';
  el('curDomain').replaceChildren(name);
  const pin = button('captureBtn');
  const block = button('blockDomainBtn');
  pin.hidden = pin.disabled = block.hidden = block.disabled = true;
  el('noteBtn').hidden = el('selectionClipBox').hidden = true;
  el('aiReceiverHint').hidden = el('aiSettingsBtn').hidden = el('historyBtn').hidden = true;
  showNote(false);
  button('clipSelectionBtn').disabled = true;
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
  const provider = aiSite(url);
  const userBlocked = settings.blockedDomains.includes(domain);
  const otherRules = settings.blockedDomains.filter(d => d !== domain);
  const blockedByRule = provider ? isAiDomainBlocked(url, otherRules) : isDomainBlocked(url, otherRules);
  if (blockedByRule || (site && !feedAllowed(url, site))) {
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
  if (provider) return showAiPage(tab.id, url, provider, version);
  const page: PageLiveStatus | null = await chrome.tabs.sendMessage(tab.id, {
    type: 'GET_PAGE_STATUS',
  }).catch(() => null);
  if (version !== refreshVersion) return;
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
  pin.classList.toggle('marked', pinStatus === 'marked');
  el('pinLabel').textContent = {
    none: '标为重要', marked: '已标为重要', queued: '标记待补传', unconfirmed: '标记待核对',
  }[pinStatus];
  const canClip = page.hasSelection && !(lastClip?.clipTabId === tab.id && lastClip.pageUrl === url);
  el('noteBtn').hidden = pin.disabled && !canClip;
  showNote(!el('noteBtn').hidden && !!input('pinNote').value);
  if (canClip) {
    button('clipSelectionBtn').disabled = false;
    el('selectionPreview').textContent = page.selectionPreview || '';
    el('selectionClipBox').hidden = false;
  }
}

const aiIssues = {
  approval: '请在工作台授权扩展 ID',
  disabled: aiReceiverLabels.disabled,
  unavailable: aiReceiverLabels.unavailable,
  paused: '请检查本机隐私暂停与 AI 对话开关',
  blocked: '工作台拒绝接收，请检查站点授权',
  invalid: '已隔离被拒消息，可手动重试',
  receipt: '工作台回执不完整，已保留待补传批次',
  destination: '旧批次仅补传到原本机地址，请切回后重试',
  storage: '本机队列读写失败，请检查浏览器存储空间',
  unsupported: '请连接新版本机工作台（默认端口 8765）',
  offline: '本机工作台离线',
  '': '',
};

let queueDrained = false;
function showAiQueue(queue?: {
  pending: number; issue: keyof typeof aiIssues; rejected?: number; lastAckAt?: number; oldestPendingAt?: number;
  filtered?: number; writeFailedAt?: number;
}) {
  const pending = queue?.pending || 0;
  const issue = aiIssues[queue?.issue || ''];
  queueDrained = !!queue?.lastAckAt && !pending && !issue && !queue.writeFailedAt;
  const date = (t: number) => new Date(t).toLocaleString('zh-CN', { hour12: false });
  const text = [
    pending && pending + ' 条 AI 消息待补传',
    queue?.rejected && '其中 ' + queue.rejected + ' 条被拒',
    issue,
  ].filter(Boolean).join(' · ');
  el('aiNotice').hidden = !text;
  el('aiNotice').textContent = text;
  el('aiQueueStatus').textContent = [
    text || (queue ? '暂无待补传的对话' : '无法确认队列状态'),
    queue?.oldestPendingAt && '最早待补传消息采集于 ' + date(queue.oldestPendingAt),
    queue?.lastAckAt && '最近收到回执 ' + date(queue.lastAckAt),
    queue?.filtered && '回执累计过滤 ' + queue.filtered + ' 条次',
    queue?.writeFailedAt && date(queue.writeFailedAt) + ' 曾入队失败，请复核该时段对话',
  ].filter(Boolean).join(' · ');
  el('aiQueueStatus').toggleAttribute('data-issue', !!issue || !!queue?.writeFailedAt);
  button('flushAiBtn').disabled = !settings.enabled || !pending;
}

function showQueue(total: number, lost: number, held = 0) {
  const queued = total - held;
  const notice = el('queueNotice');
  el('queueDetails').hidden = !total && !lost;
  notice.toggleAttribute('data-lost', lost > 0);
  notice.textContent = [
    queued && queued + ' 条记录待补传',
    held && held + ' 条已暂停',
    lost && '队列曾超限，累计丢弃 ' + lost + ' 条',
  ].filter(Boolean).join(' · ');
  el('spool').textContent = ['待补传 ' + queued + ' 条', held && held + ' 条已暂停', lost && '累计丢弃 ' + lost + ' 条',
    '已屏蔽 ' + settings.blockedDomains.length + ' 个域名'].filter(Boolean).join(' · ');
  const flush = button('flushBtn');
  if (!queued && document.activeElement === flush) el('connection').querySelector('summary')?.focus();
  flush.hidden = flush.disabled = !queued;
}

function showConnection(online: boolean) {
  button('openBtn').hidden = button('openBtn').disabled = !online;
  button('retryBtn').hidden = online;
}

async function refresh() {
  const version = ++refreshVersion;
  const status = el('status');
  let queue: { pending: number; held: number; online: boolean } | undefined;
  const focused = [button('blockDomainBtn'), button('captureBtn')].find(btn => btn === document.activeElement);
  try {
    const [res, [tab]] = await Promise.all([
      chrome.runtime.sendMessage({ type: 'GET_STATUS' }),
      chrome.tabs.query({ active: true, currentWindow: true }),
    ]);
    if (version !== refreshVersion) return;
    if (!res?.settings) throw new Error('status unavailable');
    settings = res.settings;
    const candidateWorkbench = String(res.activeHubUrl || settings.hubUrl).trim().replace(/\/+$/, '');
    workbench = isLocalHubUrl(candidateWorkbench) ? candidateWorkbench : DEFAULT_SETTINGS.hubUrl;
    status.textContent = res.online ? '本机在线' : '本机离线';
    status.dataset.state = res.online ? 'online' : 'offline';
    showConnection(!!res.online);
    const held = res.heldCount ?? 0;
    queue = { pending: res.queuedCount - held, held, online: !!res.online };
    // Pausing, eviction and withdrawal can also empty the sendable queue.
    // None proves that a particular pin or clip reached the Hub.
    if (queue.pending === 0) {
      if (pinStatus === 'queued') pinStatus = 'unconfirmed';
      if (lastClip?.spooled) {
        lastClip.spooled = false;
        clipReceipt('上次剪藏', lastClip);
      }
    }
    showQueue(res.queuedCount ?? 0, res.lostCount ?? 0, held);
    showAiQueue(res.aiQueue);
    await showPage(tab, version);
    if (version !== refreshVersion) return;
    button('settingsBtn').disabled = false;
  } catch {
    if (version !== refreshVersion) return;
    queue = undefined;
    status.textContent = '连接异常';
    status.dataset.state = 'error';
    showConnection(false);
    await showPage(undefined, version);
    if (version !== refreshVersion) return;
    el('curDomain').textContent = '当前网页';
    el('pageMeta').textContent = '无法确认采集状态，请重试';
    button('settingsBtn').disabled = true;
    el('queueDetails').hidden = true;
    el('aiNotice').hidden = true;
  }
  if (focused && !el('overview').hidden &&
      (document.activeElement === document.body || document.activeElement === focused)) {
    if (!focused.hidden && !focused.disabled) focused.focus();
    else button(button('openBtn').hidden ? 'retryBtn' : 'openBtn').focus();
  }
  return queue;
}

function renderSettings() {
  for (const key of switches) toggle(key).checked = settings[key] === true;
  for (const site of aiSiteInputs()) site.checked = !!settings.aiSites?.includes(site.value);
  input('aiExtensionId').value = chrome.runtime.id || '';
  button('copyAiIdBtn').disabled = !chrome.runtime.id;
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
  el('legacyClipLimit').hidden = settings.clipPrivacyTier !== 'local_only';
  input('allowNewClips').checked = false;
  const endpoint = select('endpoint');
  endpoint.value = settings.hubUrl;
  if (endpoint.selectedIndex < 0) endpoint.value = '';
  input('hubUrl').value = settings.hubUrl;
  input('hubUrl').hidden = !!endpoint.value;
  input('hubUrl').removeAttribute('aria-invalid');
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
  const sites = aiSiteInputs();
  if (sites.some(site => site.checked !== !!settings.aiSites?.includes(site.value))) {
    patch.aiSites = sites.filter(site => site.checked).map(site => site.value);
  }
  for (const key of switches) {
    if (key === 'trackFeed' && !feedProfiles.length) continue;
    if (toggle(key).checked !== settings[key]) patch[key] = toggle(key).checked;
  }
  const hubUrl = select('endpoint').value || input('hubUrl').value.trim();
  if (hubUrl !== settings.hubUrl) {
    if (!isLocalHubUrl(hubUrl)) {
      (el('connection') as HTMLDetailsElement).open = true;
      input('hubUrl').setAttribute('aria-invalid', 'true');
      input('hubUrl').focus();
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
  if (settings.clipPrivacyTier === 'local_only' && input('allowNewClips').checked) {
    patch.clipPrivacyTier = 'auto';
  }
  const browser = select('browserLabel');
  if (browser.selectedIndex >= 0 && browser.value !== settings.browserLabel) patch.browserLabel = browser.value;

  if (Object.keys(patch).length) {
    const result = await chrome.runtime.sendMessage({ type: 'SAVE_CONFIG', patch });
    if (!result?.settings) return feedback('设置未保存，请重试');
    settings = result.settings;
    if (patch.hubUrl !== undefined) {
      workbench = '';
      el('status').textContent = '连接中';
      delete el('status').dataset.state;
      button('openBtn').disabled = true;
      button('openBtn').hidden = button('retryBtn').hidden = true;
    }
  }
  switchView(false);
  feedback('设置已保存');
  await refresh();
}

let vaultRequest = 0;

async function refreshVault() {
  const request = ++vaultRequest;
  const pair = button('pairVaultBtn');
  const fill = button('pullFillBtn');
  const badge = el('vaultPairBadge');
  if (vault().contains(document.activeElement) && document.activeElement?.closest('button')) {
    vault().querySelector('summary')?.focus();
  }
  pair.hidden = fill.hidden = pair.disabled = fill.disabled = true;
  button('retryVaultBtn').hidden = el('manualFill').hidden = true;
  input('blindGrantToken').disabled = button('blindFillBtn').disabled = true;
  if (!domain) {
    badge.textContent = '此页面不支持填表，请打开普通网页';
    return;
  }
  badge.textContent = '检查绑定状态…';
  const state = await chrome.runtime.sendMessage({ type: 'VAULT_PAIR_STATUS' }).catch(() => null);
  if (request !== vaultRequest || !vault().open) return;
  if (!state?.online && !state?.pending) {
    badge.textContent = '未连接到本机 Vault';
    button('retryVaultBtn').hidden = false;
    return;
  }
  pair.hidden = pair.disabled = !!state.paired;
  fill.hidden = fill.disabled = !state.paired;
  el('manualFill').hidden = input('blindGrantToken').disabled = button('blindFillBtn').disabled = false;
  badge.textContent = state.paired ? '已绑定' : state.pending ? '等待确认' : '尚未绑定';
  pair.textContent = state.pending ? '去确认绑定' : '绑定自动填表';
}

// Guard user-initiated actions against navigation while the popup was open.
async function activeTab() {
  const expected = currentTab;
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!matchesPage(expected)) return;
  if (domain && matchesPage(tab)) return expected;
  feedback('当前页面已改变，请重新打开扩展');
}

async function capture(clip: boolean) {
  const note = input('pinNote');
  const draft = note.value;
  const text = el('noteBox').hidden ? '' : draft.trim();
  const tab = await activeTab();
  if (tab?.id === undefined || aiSite(tab.url || '') || note.value !== draft || (text && el('noteBox').hidden)) return;
  const res: ClipSelectionResult | null = await chrome.tabs.sendMessage(tab.id, {
    type: clip ? 'CLIP_SELECTION' : 'CAPTURE_NOW', pageUrl: tab.url, note: text,
  }).catch(() => null);
  const current = matchesPage(tab);
  if (typeof res?.ok !== 'boolean' || (clip && res.ok && (typeof res.sourceId !== 'string' || !res.sourceId.trim()))) {
    if (!current) return;
    return feedback(clip ? '无法确认剪藏，请在工作台核对。' : '无法确认标记，请在工作台核对。');
  }
  // Preserve Undo for a confirmed clip even if the user already moved on.
  if (clip && res.ok) {
    const label = res.spooled ? '剪藏待补传' : '已剪藏选中文字';
    clipReceipt(current ? label : '上次剪藏', {
      sourceId: res.sourceId, activeHubUrl: res.activeHubUrl, clipTabId: tab.id,
      pageUrl: tab.url, spooled: res.spooled,
    });
  }
  if (!current) return;
  if (!res.ok) {
    return feedback(res.reason === 'content_too_short' ? '未找到正文，可选中文字后剪藏' :
      clip ? '剪藏失败，请重新选择文字' : '未能标记，请刷新网页后重试');
  }
  if (note.value === draft) {
    note.value = '';
    showNote(false);
  }
  if (!clip) pinStatus = res.spooled ? 'queued' : 'marked';
  feedback();
  await refresh();
  if (clip && matchesPage(tab)) followAction('clipSelectionBtn', 'undoClipBtn');
}

async function changeDomain() {
  const site = domain;
  const unblock = settings.blockedDomains.includes(site);
  const tab = await activeTab();
  if (!tab) return;
  const result = await chrome.runtime.sendMessage({ type: 'BLOCK_DOMAIN', domain: site, unblock });
  if (!matchesPage(tab)) return;
  if (!result?.ok) return feedback('未能更改本站设置，请重试');
  input('pinNote').value = '';
  feedback(unblock ? '已恢复本站扩展采集' : '');
  await refresh();
}

async function fillVault(manual: boolean) {
  const request = vaultRequest;
  const field = input('blindGrantToken');
  const grantToken = field.value.trim();
  if (manual && !grantToken) return feedback('请先填写一次性令牌');
  const tab = await activeTab();
  if (tab?.id === undefined || request !== vaultRequest || !vault().open ||
      (manual && (!(el('manualFill') as HTMLDetailsElement).open || field.value.trim() !== grantToken))) return;
  const res = await chrome.runtime.sendMessage(manual
    ? { type: 'VAULT_BLIND_FILL', grantToken, tabId: tab.id, pageUrl: tab.url }
    : { type: 'VAULT_POLL_PENDING_FILL', tabId: tab.id, pageUrl: tab.url });
  if (!matchesPage(tab) || request !== vaultRequest || !vault().open) return;
  if (!res?.ok) return feedback('未能填表，请检查授权与当前网站');
  if (!manual && !res.hasPending) return feedback('本站暂无待填授权');
  if (manual && field.value.trim() === grantToken) field.value = '';
  const count = res.filledFields?.length || 0;
  feedback(count ? '已填写 ' + count + ' 个字段' : '未找到匹配的输入框');
}

function action(id: string, run: () => Promise<void>) {
  const btn = button(id);
  btn.addEventListener('click', async () => {
    if (btn.dataset.busy || btn.hidden || btn.disabled) return;
    btn.dataset.busy = '1';
    btn.setAttribute('aria-busy', 'true');
    try {
      await run();
    } catch {
      feedback('操作未完成，请重新打开扩展后重试');
    } finally {
      btn.removeAttribute('aria-busy');
      delete btn.dataset.busy;
    }
  });
}

document.addEventListener('DOMContentLoaded', () => {
  void refresh();
  button('settingsBtn').addEventListener('click', () => switchView(true));
  bindHistoryPanel(() => settings, () => currentTab, activeTab);
  for (const [id, target] of [['aiSettingsBtn', 'aiSection'], ['historyBtn', 'historySection']]) {
    button(id).addEventListener('click', () => {
      switchView(true);
      const section = el(target) as HTMLDetailsElement;
      section.open = true;
      section.querySelector('summary')?.focus();
    });
  }
  button('backBtn').addEventListener('click', () => switchView(false));
  button('queueDetails').addEventListener('click', () => {
    switchView(true);
    (el('connection') as HTMLDetailsElement).open = true;
    el('connection').querySelector('summary')?.focus();
  });
  button('noteBtn').addEventListener('click', () => {
    if (!el('noteBox').hidden) input('pinNote').value = '';
    showNote(el('noteBox').hidden, true);
  });
  for (const detail of document.querySelectorAll('details')) {
    detail.addEventListener('toggle', () => {
      if (detail.open) detail.scrollIntoView?.({ block: 'nearest' });
      if (detail.open && detail.id === 'aiSection') void checkAiReceiver();
    });
  }
  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || event.isComposing || event.defaultPrevented) return;
    if (!el('settingsView').hidden) {
      const detail = document.activeElement?.closest('details[open]');
      if (detail instanceof HTMLDetailsElement) {
        detail.open = false;
        detail.querySelector('summary')?.focus();
      } else {
        switchView(false);
      }
    } else if (!el('noteBox').hidden) {
      button('noteBtn').click();
      button('noteBtn').focus();
    } else return;
    event.preventDefault();
  });
  select('endpoint').addEventListener('change', () => {
    const field = input('hubUrl');
    field.hidden = !!select('endpoint').value;
    field.removeAttribute('aria-invalid');
    feedback();
    if (!field.hidden) field.select();
  });
  input('hubUrl').addEventListener('input', () => input('hubUrl').removeAttribute('aria-invalid'));
  action('retryBtn', async () => {
    feedback();
    await refresh();
    if (!button('openBtn').hidden) followAction('retryBtn', 'openBtn');
    else if (el('status').dataset.state === 'offline') feedback('请打开本机 Raw Memory 后重试');
  });
  action('openBtn', async () => {
    const ai = aiSite(currentTab?.url || '');
    if (ai && !isLocalHubUrl(settings.hubUrl)) return feedback('请检查本机地址');
    await chrome.tabs.create({ url: ai ? settings.hubUrl + '/#channels/ai_chat' : workbench + '/#channels/browser' });
  });
  action('aiReceiverCheck', checkAiReceiver);
  action('aiPairBtn', async () => {
    const base = settings.hubUrl;
    if (!isLocalHubUrl(base)) return feedback('请检查本机地址');
    if (base !== (select('endpoint').value || input('hubUrl').value.trim())) {
      return feedback('请先保存本机地址，再打开配对页');
    }
    await chrome.tabs.create({ url: base + '/#channels/ai_chat?pair=1' });
  });
  action('copyAiIdBtn', async () => {
    try {
      await navigator.clipboard.writeText(chrome.runtime.id);
      feedback('已复制扩展 ID');
    } catch {
      input('aiExtensionId').select();
      feedback('请手动复制选中的扩展 ID');
    }
  });
  action('flushAiBtn', async () => {
    const queue = await chrome.runtime.sendMessage({ type: 'FLUSH_AI' });
    if (typeof queue?.pending !== 'number') return feedback('无法确认补传结果，请重试');
    feedback(queue.issue || queue.pending ? '仍有对话未补传，请检查队列状态' : 'AI 对话队列已清空');
    await refresh();
  });
  action('saveBtn', saveSettings);
  action('blockDomainBtn', changeDomain);
  action('captureBtn', () => capture(false));
  action('clipSelectionBtn', () => capture(true));
  action('undoClipBtn', async () => {
    if (!lastClip?.sourceId) return;
    const clip = lastClip;
    const { sourceId, activeHubUrl, clipTabId } = clip;
    const res = await chrome.runtime.sendMessage({ type: 'REVOKE_EVENT', sourceId, activeHubUrl, clipTabId }).catch(() => null);
    if (lastClip !== clip) return;
    if (res?.error === 'permission_denied' || res?.error === 'forbidden') {
      clipReceipt();
      return feedback('未确认撤销，请在工作台核对并删除这条剪藏');
    }
    if (!res?.ok) return clipReceipt('未能撤销，请重试', clip);
    clipReceipt();
    feedback(res.removedFromSpool && !res.revokedOnHub ? '已从待补传队列移除' : '已撤销剪藏');
    await refresh();
    if (!el('selectionClipBox').hidden) followAction('undoClipBtn', 'clipSelectionBtn');
  });
  action('flushBtn', async () => {
    const res = await chrome.runtime.sendMessage({ type: 'FLUSH_SPOOL' });
    if (typeof res?.sent !== 'number' || typeof res.remaining !== 'number') {
      return feedback('补传结果未知，请检查本机连接');
    }
    const queue = await refresh();
    if (!queue) return;
    const { pending, held } = queue;
    feedback([
      res.sent && '已补传 ' + res.sent + ' 条',
      pending && '仍有 ' + pending + ' 条待补传' + (queue.online ? '' : '，请检查本机连接'),
      held && held + ' 条已暂停',
    ].filter(Boolean).join(' · ') || '当前没有待补传记录');
  });
  vault().addEventListener('toggle', () => {
    if (vault().open) void refreshVault();
    else {
      vaultRequest++;
      (el('manualFill') as HTMLDetailsElement).open = false;
      input('blindGrantToken').value = '';
    }
  });
  el('manualFill').addEventListener('toggle', () => {
    if (!(el('manualFill') as HTMLDetailsElement).open) input('blindGrantToken').value = '';
  });
  action('retryVaultBtn', refreshVault);
  action('pairVaultBtn', async () => {
    const request = vaultRequest;
    const result = await chrome.runtime.sendMessage({ type: 'VAULT_PAIR_START' });
    if (request !== vaultRequest || !vault().open) return;
    if (!result?.ok) return feedback('未能发起授权，请检查本机连接');
    feedback(result.alreadyPaired ? '已绑定自动填表' : '请在 Raw Memory 中确认授权自动填表');
    await refreshVault();
  });
  action('pullFillBtn', () => fillVault(false));
  action('blindFillBtn', () => fillVault(true));
}, { once: true });
