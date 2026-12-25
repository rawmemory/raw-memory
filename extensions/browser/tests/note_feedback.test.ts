import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { beginNoteFeedback, dismissNoteFeedback, NOTE_FEEDBACK_ID } from '../src/note_feedback';
import { isExcludedInteractionNode } from '../src/extractor';

function receipt() {
  const host = document.getElementById(NOTE_FEEDBACK_ID)!;
  const root = host.shadowRoot!;
  return {
    host, icon: root.querySelector('.icon')!, message: root.querySelector('[role=status]')!,
    button: root.querySelector('button')!,
  };
}

describe('Note feedback', () => {
  beforeEach(() => { vi.useFakeTimers(); });
  afterEach(() => {
    dismissNoteFeedback();
    document.body.replaceChildren();
    vi.useRealTimers();
  });

  it.each([
    ['page', '已记下这个网页'], ['post', '已记下这条帖子'], ['selection', '已记下这段文字'],
  ] as const)('acknowledges the %s command before confirming it', (target, text) => {
    const input = document.createElement('button');
    document.body.append(input);
    input.focus();
    const feedback = beginNoteFeedback({ x: 1, y: 2 });
    const { host, icon, message, button } = receipt();
    expect(message.textContent).toBe('正在记录…');
    expect(button.hidden).toBe(true);
    expect(isExcludedInteractionNode(host)).toBe(true);
    expect(host.style.getPropertyValue('--note-x')).toBe('8px');
    const revoke = vi.fn(async () => true);
    feedback.confirm(target, false, revoke);
    expect(message.textContent).toBe(text);
    expect(icon.textContent).toBe('✓');
    expect(document.activeElement).toBe(input);
    expect(button.hidden).toBe(false);
    button.click();
    expect(revoke).not.toHaveBeenCalled(); // A page script cannot revoke a real Note.
    vi.advanceTimersByTime(1099);
    expect(host.isConnected).toBe(true);
    vi.advanceTimersByTime(101);
    expect(host.isConnected).toBe(false);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('distinguishes a local queue receipt and waits for keyboard users', () => {
    const feedback = beginNoteFeedback();
    feedback.confirm('post', true, async () => true);
    const { host, message, icon, button } = receipt();
    expect(message.textContent).toContain('暂存');
    expect(icon.textContent).not.toBe('✓');
    button.focus();
    vi.advanceTimersByTime(5000);
    expect(host.isConnected).toBe(true);
    button.blur();
    vi.advanceTimersByTime(4000);
    expect(host.isConnected).toBe(false);
  });

  it('skips the pending flash on fast delivery and pauses dismissal during undo intent', () => {
    const feedback = beginNoteFeedback({ x: 240, y: 150 });
    const { host, button } = receipt();
    const row = host.shadowRoot!.querySelector<HTMLElement>('.receipt')!;
    expect(row.dataset.visible).toBeUndefined();
    vi.advanceTimersByTime(70);
    feedback.confirm('page', false, async () => true);
    expect(row.dataset.visible).toBeDefined();
    vi.advanceTimersByTime(1100);
    expect(row.dataset.visible).toBeUndefined();
    row.dispatchEvent(new MouseEvent('mouseenter'));
    expect(row.dataset.visible).toBeDefined();
    button.focus();
    row.dispatchEvent(new MouseEvent('mouseleave'));
    vi.advanceTimersByTime(3000);
    expect(host.isConnected).toBe(true);
    button.blur();
    vi.advanceTimersByTime(1200);
    expect(host.isConnected).toBe(false);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('reveals a slow request once and cancels all pending work on replacement', () => {
    const first = beginNoteFeedback();
    const row = receipt().host.shadowRoot!.querySelector<HTMLElement>('.receipt')!;
    vi.advanceTimersByTime(160);
    expect(row.dataset.visible).toBeDefined();
    first.fail('未能保存，请重试');
    vi.advanceTimersByTime(1200);
    expect(receipt().host.isConnected).toBe(true);
    beginNoteFeedback();
    dismissNoteFeedback();
    expect(vi.getTimerCount()).toBe(0);
  });

  it('ignores late replies after another Note or navigation', () => {
    const old = beginNoteFeedback();
    const latest = beginNoteFeedback();
    latest.fail('未能保存，请重试');
    old.confirm('page', false, async () => true);
    expect(document.querySelectorAll('#' + NOTE_FEEDBACK_ID)).toHaveLength(1);
    expect(receipt().message.textContent).toContain('未能保存');
    expect(receipt().button.hidden).toBe(true);
    dismissNoteFeedback();
    latest.confirm('page', false, async () => true);
    expect(document.getElementById(NOTE_FEEDBACK_ID)).toBeNull();
    expect(vi.getTimerCount()).toBe(0);
  });
});

it('dismisses the focused receipt with Escape without invoking undo', () => {
  const revoke = vi.fn(async () => true);
  beginNoteFeedback().confirm('page', false, revoke);
  const { host, button } = receipt();
  button.focus();
  button.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
  expect(host.isConnected).toBe(false);
  expect(revoke).not.toHaveBeenCalled();
});
