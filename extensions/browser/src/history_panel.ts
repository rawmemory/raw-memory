import { BACKFILL, backfillSite, type OtherSite } from './ai_backfill';
import { INVENTORIES, isHistoryStart, type HistoryAction, type HistoryStatus } from './ai_history';
import { isAiDomainBlocked } from './sanitizer';
import type { ExtensionSettings } from './types';

const phases = {
  off: '历史同步未开启',
  discovering: '正在查找历史会话',
  reading: '正在读取会话',
  paused: '同步已暂停，进度已保留',
  done: '本轮同步已结束',
  blocked: '同步遇到问题',
};

// Only display local strings. A failed response may contain private page data.
const hints: Record<string, string> = {
  disabled: '请先开启扩展采集，在「云端接入」勾选 ChatGPT 并保存。',
  approval: '请在本机工作台的「AI 对话 → 云端接入」允许此扩展写入。',
  offline: '无法连接本机工作台，请检查服务和端口。',
  backoff: '站点限流或暂时不可用。已停止所有读取，请稍后再继续同步。',
  privacy: '请检查工作台的隐私暂停与 AI 对话开关。',
  login: '请在普通窗口登录 ChatGPT，确认能看到会话列表后重试。',
  account: '无法确认是同一账号，请切回原账号后重试。',
  tab: '请在普通窗口打开已登录的 chatgpt.com 首页或会话，再打开扩展。',
  changed: '当前页面已改变，请重新打开扩展。',
  list: '无法读取历史列表，请检查登录状态和侧边栏。',
  unreadable: '部分会话无法读取，请检查页面能否正常打开。',
  timeout: '页面加载超时，请稍后重试。',
  storage: '同步进度读写失败，请检查浏览器存储空间。',
  cancelled: '本次读取已取消。',
  limit: '已达到本轮读取上限，可能还有会话未读。',
  partial: '部分记录有缺口，可重试或从工作台导入历史文件。',
  interrupted: '上次同步中断，可从已保存的进度继续。',
  invalid: '无法确认同步状态，请重新打开扩展。',
  busy: '正在处理上一次请求，请稍后再试。',
  empty: '本次没有读取到对话，请检查账号和会话列表。',
  stale: '同步状态已改变，请重新打开扩展。',
};

const count = (n: number) => Number.isSafeInteger(n) && n >= 0 ? String(n) : '—';

const errorLabels: Record<string, string> = {
  login: '需登录', account: '账号待确认', offline: '工作台离线', timeout: '超时',
  list: '列表不可读', unreadable: '无法读取', limit: '读取受限', partial: '有缺口',
  changed: '页面已变更', interrupted: '中断', approval: '未授权', privacy: '隐私暂停',
};

export function bindHistoryPanel(
  settings: () => ExtensionSettings,
  current: () => chrome.tabs.Tab | undefined,
  activeTab: () => Promise<chrome.tabs.Tab | undefined>,
) {
  const el = (id: string) => document.getElementById('history' + id)!;
  const section = el('Section') as HTMLDetailsElement;
  const controls = el('Controls') as HTMLFieldSetElement;
  const extended = el('Extended') as HTMLInputElement;
  const daily = el('Daily') as HTMLInputElement;
  const start = el('Start') as HTMLButtonElement;
  let other:OtherSite|null=null;
  const label=()=>other?BACKFILL[other].label:'ChatGPT';
  function hintFor(key:string) {
    if (other && key==='tab') return '请打开已登录的'+label()+'首页或普通会话，再打开扩展。';
    if (other && key==='account') return '当前侧栏与授权时不一致。请确认账号及历史列表，必要时清除进度并重新授权。';
    if (other && key==='empty') return '没有找到可核实的历史入口。请确认登录状态并展开侧栏。';
    return (Object.hasOwn(hints,key)?hints[key]:hints.invalid).replace('ChatGPT',label());
  }
  const enabled = document.getElementById('enabled') as HTMLInputElement;
  const hub = document.getElementById('hubUrl') as HTMLInputElement;
  let state: HistoryStatus | undefined;
  let timer: number | undefined;
  let request = 0;
  let busy = false;
  let unreadable = false;

  function restriction() {
    const tab = current();
    const cfg = settings();
    if (tab?.incognito || !tab?.url || (other ? backfillSite(tab.url)!==other : !isHistoryStart(tab.url))) return hintFor('tab');
    const key=other??'chatgpt';
    const site=document.querySelector<HTMLInputElement>('#aiSites [value="'+key+'"]');
    if (!cfg.enabled || !cfg.aiSites?.includes(key) || isAiDomainBlocked(tab.url,cfg.blockedDomains)) {
      return hintFor('disabled');
    }
    if (!site?.checked || !enabled.checked || hub.value.trim() !== cfg.hubUrl) {
      return '采集设置有改动，请先保存或返回后重新打开。';
    }
    return '';
  }

  function render(error = '') {
    const s = state;
    const running = s?.phase === 'reading' || s?.phase === 'discovering';
    const off = !s || s.phase === 'off';
    el('Phase').textContent = s && !unreadable ? phases[s.phase] : '无法读取同步进度';
    el('Report').hidden = off;
    if (s && !off) {
      el('Found').textContent = count(s.found);
      el('Saved').textContent = count(s.saved);
      el('Pending').textContent = count(s.pending);
      el('Gaps').textContent = '已保存的会话中有 ' + count(s.partial) + ' 个不完整，另有 ' + count(s.failed) + ' 个失败。';
      el('Gaps').toggleAttribute('data-issue', !!(s.partial || s.failed));
      const reasons = Object.entries(errorLabels).flatMap(([code, label]) => {
        const n = s.errors?.[code] ?? 0;
        return n > 0 && Number.isSafeInteger(n) ? [label + ' ' + n] : [];
      });
      el('Reasons').textContent = reasons.join(' · ');
      el('Reasons').hidden = !reasons.length;
      el('Messages').textContent = count(s.messages) + ' 条消息，' + count(s.undated) + ' 条缺少发送时间。';
      el('Scope').textContent = s.scanned
        ? '已读到可见列表底部，未列出的会话可能缺失。'
        : '尚未确认已读到列表底部。';
      const coverage = el('Coverage');
      coverage.hidden = !s.extended || !s.sources || !s.counts;
      if (!coverage.hidden) {
        const labels = {sidebar:'侧栏',normal:'独立普通列表',archived:'归档',project:'项目'};
        const level = {visible:'网页可见',complete:'分页结束',partial:'有缺口',unavailable:'未核实'};
        coverage.textContent = INVENTORIES.map(k=>{
          const state = s.sources![k];
          return labels[k] + ' ' + (state === 'unavailable' ? '' : count(s.counts![k]) + ' · ') + (level[state] || '未核实');
        }).join('，') + '。按 ID 去重后，侧栏以外发现 ' + count(s.additional ?? 0) + ' 个。可在工作台用导出文件核对覆盖率。';
      }
      const increment = el('Incremental');
      increment.hidden = !s.skipped || s.phase==='discovering';
      increment.textContent = '本轮按更新时间跳过 ' + count(s.skipped ?? 0) + ' 个会话。逐个复核会重新打开所有已发现的会话。';
      const time = new Date(s.updatedAt);
      const updated = s.updatedAt > 0 && Number.isFinite(time.getTime())
        ? ' · ' + time.toLocaleString('zh-CN', {month:'numeric', day:'numeric', hour:'2-digit', minute:'2-digit'}) + ' 更新'
        : '';
      el('Updated').textContent = (s.automatic ? '每日检查已开启' : '每日检查已关闭') + updated;
    }
    const gate = restriction();
    const reason = error || s?.reason;
    const issue = !reason ? '' : hintFor(reason);
    const hint = unreadable
      ? '请检查浏览器存储空间，或清除进度后重新开始。'
      : [issue, !running && gate].filter(Boolean).join(' ');
    el('Hint').textContent = hint;
    el('Hint').hidden = !hint;
    controls.hidden = !s && !unreadable;
    el('Pause').hidden = !running;
    const changing = daily.checked !== s?.automatic || extended.checked !== !!s?.extended;
    el('Resume').hidden = changing || !!gate || !(s?.phase === 'paused' || s?.phase === 'blocked');
    el('Refresh').hidden = changing || !!gate || s?.phase !== 'done';
    el('Rescan').hidden = el('Refresh').hidden;
    el('Retry').hidden = changing || !!gate || off || running || !(s?.failed || s?.partial ||
      (s?.phase==='done' && (s.reason==='partial' || !s.scanned)));
    el('Setup').hidden = unreadable || running || !!gate;
    el('DailyHint').hidden = !daily.checked;
    el('Disable').hidden = off && !unreadable;
    start.hidden = !off && !changing;
    start.textContent = off ? '允许并开始同步' : '应用更改并重新同步';
  }

  async function send(action: HistoryAction) {
    if (!section.open || busy) return;
    const id = ++request;
    window.clearTimeout(timer);
    const first = !state;
    const reading = ['start', 'resume', 'retry', 'refresh', 'rescan'].includes(action);
    if (reading && restriction()) return render();
    busy = controls.disabled = action !== 'status';
    try {
      const tab = reading ? await activeTab() : undefined;
      if (id !== request || !section.open) return;
      if (reading && (tab?.id === undefined || restriction())) return render('changed');
      const result = await chrome.runtime.sendMessage({
        type: 'AI_HISTORY_CONTROL', action,...(other?{site:other}:{}),
        ...(tab ? {tabId: tab.id} : {}),
        ...(action === 'start' ? {automatic: daily.checked,...(!other && extended.checked ? {extended:true} : {})} : {}),
      });
      if (id !== request || !section.open) return;
      const next: HistoryStatus | undefined = result?.status;
      if (next && Object.hasOwn(phases, next.phase)) {
        state = next;
        daily.checked = next.automatic === true;
        extended.checked = next.extended === true;
      } else if (result?.ok) throw new Error('Missing history status');
      // A corrupt checkpoint looks off, but only stop can clear it without loading it.
      if (result?.ok) unreadable = false;
      else if (result?.error === 'storage' && (!state || state.phase === 'off')) unreadable = true;
      render(result?.ok ? '' : result?.error || 'invalid');
      if (first) section.scrollIntoView?.({block: 'start'});
      if (state?.phase === 'reading' || state?.phase === 'discovering') {
        timer = window.setTimeout(() => void send('status'), 2000);
      }
    } catch {
      if (id === request && section.open) render('invalid');
    } finally {
      if (id === request) busy = controls.disabled = false;
    }
  }

  for (const action of ['start', 'pause', 'resume', 'retry', 'refresh', 'rescan', 'stop'] as const) {
    const btn = el(action[0].toUpperCase() + action.slice(1));
    btn.addEventListener('click', () => {
      if (!btn.closest('[hidden]')) void send(action);
    });
  }
  for (const field of [daily, extended, enabled, hub, ...document.querySelectorAll('#aiSites input')]) {
    field.addEventListener('input', () => { if (section.open && state) render(); });
  }
  section.addEventListener('toggle', () => {
    ++request;
    window.clearTimeout(timer);
    busy = controls.disabled = false;
    unreadable = false;
    state = undefined;
    controls.hidden = el('Report').hidden = el('Hint').hidden = true;
    daily.checked = extended.checked = false;
    if (!section.open) return;
    other=backfillSite(current()?.url??'');
    section.querySelector('summary')!.textContent=label()+' 历史同步';
    extended.parentElement!.hidden=el('ExtendedHint').hidden=!!other;
    el('ScopeHint').hidden=!other;
    if (other) el('ScopeHint').textContent=(other==='kimi'?'扫描历史页和侧栏。':'扫描本站侧栏可见的普通会话。')+
      '扩展会在后台打开会话并向上加载消息，网站可能留下访问记录。请展开侧栏，账号或列表变化时可能需要重新授权。';
    if (current()?.incognito) {
      el('Phase').textContent = '无痕窗口不支持历史同步';
      return;
    }
    el('Phase').textContent = '检查进度中…';
    void send('status');
  });
}
