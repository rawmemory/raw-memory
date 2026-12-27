// A receipt belongs to one menu command. Never put captured text, URLs or event IDs in the DOM.
export const NOTE_FEEDBACK_ID = 'context-hub-note-feedback';
export type MenuPoint = { x: number; y: number };

const PENDING_DELAY = 160;
const FADE_MS = 100;
const SAVED_MS = 1200;
const GAP = 8;

const styles = `
  :host {
    all: initial !important; position: fixed !important; inset: var(--note-y, 0px) auto auto var(--note-x, 0px) !important;
    display: block !important; width: 214px !important; max-width: calc(100vw - 16px) !important;
    margin: 0 !important; padding: 0 !important; border: 0 !important;
    pointer-events: none !important; background: transparent !important; overflow: visible !important; z-index: 2147483647 !important;
  }
  .receipt {
    display: flex; align-items: center; gap: 6px; min-height: 36px; padding: 0 12px; pointer-events: auto;
    border-radius: 18px; color: #fafafa; background: #202124;
    box-shadow: inset 0 0 0 1px #ffffff1a, 0 3px 12px #0002, 0 8px 24px #0002;
    font: 500 12.5px/1.4 -apple-system, BlinkMacSystemFont, "PingFang SC", system-ui, sans-serif;
    user-select: none; opacity: 0; transition: opacity ${FADE_MS}ms ease-out;
  }
  .receipt[data-visible] { opacity: 1; }
  .receipt[data-state=pending]:not([data-visible]) { visibility: hidden; }
  [role=status] { flex: 1; overflow-wrap: anywhere; }
  .icon { display: grid; place-items: center; width: 16px; height: 16px; flex: none;
    border-radius: 50%; background: #ffffff22; font: 600 12px/1 system-ui; }
  [data-state=saved] .icon { background: #81c995; color: #102e1d; }
  [data-state=queued] .icon { color: #f6c873; }
  [data-state=error] .icon, [data-state=retry] .icon { background: #f4afa9; color: #5a120f; }
  button { margin-right: -8px; padding: 0 9px; height: 30px; border: none; border-radius: 10px;
    font: inherit; color: #a8c7fa; background: transparent; white-space: nowrap; cursor: pointer; }
  button:hover { background: #ffffff14; }
  button:focus-visible { outline: 2px solid currentColor; }
  @media (prefers-reduced-motion: reduce) { .receipt { transition: none; } }
  @media (forced-colors: active) { .receipt { outline: 1px solid CanvasText; } }
`;

let current: HTMLElement | undefined;
let timer: number | undefined;

export function dismissNoteFeedback() {
  window.clearTimeout(timer);
  current?.remove();
  current = undefined;
}

export function beginNoteFeedback(point?: MenuPoint, target?: Element) {
  dismissNoteFeedback();
  const host = document.createElement('div');
  current = host;
  host.id = NOTE_FEEDBACK_ID;
  const root = host.attachShadow({ mode: 'open' });
  const style = document.createElement('style');
  style.textContent = styles;
  const row = document.createElement('div');
  row.className = 'receipt';
  const icon = document.createElement('span');
  icon.className = 'icon';
  icon.setAttribute('aria-hidden', 'true');
  const label = document.createElement('span');
  label.setAttribute('role', 'status');
  const undo = document.createElement('button');
  undo.type = 'button';
  undo.textContent = '撤销';
  row.append(icon, label, undo);
  root.append(style, row);
  // Outside an active modal the browser makes even top-layer buttons inert.
  let modal = target?.closest('dialog:modal');
  let tree = target?.getRootNode();
  while (!modal && tree instanceof ShadowRoot) {
    modal = tree.host.closest('dialog:modal');
    tree = tree.host.getRootNode();
  }
  (modal ?? document.documentElement).append(host);
  // Manual popovers stay above site dialogs without taking focus or dismissing other popovers.
  if (host.showPopover) {
    host.popover = 'manual';
    try { host.showPopover(); } catch { host.removeAttribute('popover'); }
  }

  // Anchor the outer box once. Pending, confirmed and undo share a footprint.
  // The initial pointer stays just outside the receipt, so it cannot keep itself open.
  undo.hidden = true;
  const w = row.offsetWidth, h = row.offsetHeight;
  const x = point?.x ?? innerWidth / 2;
  const y = point?.y ?? 8;
  const top = y + h + GAP * 2 <= innerHeight ? y + GAP : y - h - GAP;
  host.style.setProperty('--note-x', Math.max(8, Math.min(x - w / 2, innerWidth - w - 8)) + 'px', 'important');
  host.style.setProperty('--note-y', Math.max(8, Math.min(top, innerHeight - h - 8)) + 'px', 'important');

  let duration = 0;
  function schedule(ms: number) {
    if (host !== current) return;
    window.clearTimeout(timer);
    row.dataset.visible = '';
    if (!ms || (!undo.hidden && (row.matches(':hover') || root.activeElement))) return;
    timer = window.setTimeout(() => {
      if (host !== current) return;
      delete row.dataset.visible;
      timer = window.setTimeout(dismissNoteFeedback, FADE_MS);
    }, ms - FADE_MS);
  }
  row.addEventListener('mouseenter', () => { if (!undo.hidden) schedule(0); });
  row.addEventListener('mouseleave', () => { if (!undo.hidden) schedule(duration); });
  undo.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || host !== current) return;
    event.preventDefault();
    event.stopPropagation();
    dismissNoteFeedback();
  });
  undo.addEventListener('focus', () => schedule(0));
  undo.addEventListener('blur', () => schedule(duration));

  function render(state: 'pending' | 'saved' | 'queued' | 'error' | 'undone' | 'retry', text: string, ms: number) {
    if (current !== host) return;
    row.dataset.state = state;
    icon.textContent = { pending: '…', saved: '✓', queued: '◷', error: '!', retry: '!', undone: '↶' }[state];
    label.textContent = text;
    undo.hidden = state !== 'saved' && state !== 'queued' && state !== 'retry';
    duration = ms;
    if (state === 'pending') {
      // Fast local writes should show one result, never a flash of progress.
      timer = window.setTimeout(() => schedule(0), PENDING_DELAY);
    } else {
      schedule(ms);
    }
  }

  render('pending', '正在记录…', 0);
  return {
    fail(message: string) { render('error', message, 3500); },
    confirm(target: 'page' | 'post' | 'selection', queued: boolean, revoke: () => Promise<boolean | 'denied'>) {
      if (host !== current) return;
      const text = { page: '已记下这个网页', post: '已记下这条帖子', selection: '已记下这段文字' }[target];
      render(queued ? 'queued' : 'saved', queued ? '已暂存，稍后自动写入' : text, queued ? 2400 : SAVED_MS);
      undo.addEventListener('click', async event => {
        if (!event.isTrusted || host !== current || undo.hasAttribute('aria-disabled')) return;
        // Disabling a focused button drops keyboard focus on a failed undo.
        undo.setAttribute('aria-disabled', 'true');
        duration = 0;
        schedule(0);
        const removed = await revoke().catch(() => false);
        if (host !== current) return;
        if (removed === 'denied') render('error', '未确认撤销，请在工作台核对并删除', 6000);
        else if (removed) render('undone', '已撤销标记', 800);
        else {
          undo.removeAttribute('aria-disabled');
          undo.textContent = '重试撤销';
          render('retry', '撤销失败', 4000);
        }
      });
    },
  };
}
