import { isDomainBlocked } from '../src/sanitizer';
import { describe, expect, it, vi } from 'vitest';
import { reportPresence } from '../src/background';
import { DEFAULT_SETTINGS } from '../src/types';

describe('read-for-agent presence', () => {
  it('sends no identity, credentials or browsing state', async () => {
    const send = vi.fn().mockResolvedValue({ ok: true });
    await reportPresence({ ...DEFAULT_SETTINGS, ownerToken: 'test-only', browserLabel: 'Test A' }, send);
    expect(send.mock.calls).toEqual([[DEFAULT_SETTINGS.hubUrl + '/api/v2/health?client=browser-mv3', {
      headers: { 'X-RawMemory-Client': 'browser-mv3' },
      method: 'GET', credentials: 'omit', cache: 'no-store', redirect: 'error', signal: expect.anything(),
    }]]);
  });

  it('does nothing when paused or configured outside the explicit loopback scope', async () => {
    const send = vi.fn();
    await reportPresence({ ...DEFAULT_SETTINGS, enabled: false }, send);
    for (const hubUrl of ['https://invalid.example', 'http://localhost/a', 'http://localhost.example']) {
      await reportPresence({ ...DEFAULT_SETTINGS, hubUrl }, send);
    }
    expect(send).not.toHaveBeenCalled();
  });
});

it('keeps private conversation sites out of generic reading and link capture', () => {
  for (const host of ['chatgpt.com', 'chat.openai.com', 'claude.ai', 'gemini.google.com',
    'chat.deepseek.com', 'www.doubao.com', 'www.kimi.com', 'kimi.moonshot.cn', 'qianwen.com',
    'tongyi.aliyun.com', 'chat.qwen.ai', 'yuanbao.tencent.com']) {
    expect(isDomainBlocked('https://' + host + './thread')).toBe(true);
  }
  expect(isDomainBlocked('https://docs.example.org/article')).toBe(false);
});
