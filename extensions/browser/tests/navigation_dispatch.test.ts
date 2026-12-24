// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest';
import { PendingNavigation } from '../src/navigation';

afterEach(() => { vi.useRealTimers(); });

it('waits for a downstream cancellation, even when propagation stops', () => {
  vi.useFakeTimers();
  const queue = new PendingNavigation();
  const send = vi.fn();
  const element = document.createElement('button');
  element.addEventListener('click', e => queue.observe(e, send), true);
  element.addEventListener('click', e => { e.preventDefault(); e.stopPropagation(); });
  element.click();
  vi.runAllTimers();
  queue.flush();
  expect(send).not.toHaveBeenCalled();
});

it('accepts one real lead once on pagehide or when the timer fires', () => {
  vi.useFakeTimers();
  const queue = new PendingNavigation();
  const send = vi.fn();
  const element = document.createElement('button');
  element.addEventListener('click', e => queue.observe(e, send), true);
  element.click();
  expect(send).not.toHaveBeenCalled();
  queue.flush();
  vi.runAllTimers();
  expect(send).toHaveBeenCalledTimes(1);
  element.click();
  vi.runAllTimers();
  queue.flush();
  expect(send).toHaveBeenCalledTimes(2);
});
