import { afterEach, describe, expect, it, vi } from 'vitest';
import { excludedMessage } from '../src/ai_markdown';
import { readAiPage } from '../src/ai_sites';

const url = 'https://chat.deepseek.com/a/chat/s/fixture-session';

afterEach(() => {
  document.body.replaceChildren();
  vi.restoreAllMocks();
});

describe('inactive panes nested inside a visible conversation', () => {
  it.each([
    'data-transcript-hidden="true"',
    'data-surface-pane-active="false"',
    'data-session-switch-state="loading"',
  ])('skips text, previews, dates and generation controls under %s', attribute => {
    document.body.innerHTML = '<main><div class="ds-user-message">Question</div>' +
      '<div class="ds-assistant-message">Answer<section ' + attribute + '><div>' +
      'Old text<img><time datetime="2024-01-01T00:00:00Z"></time>' +
      '<div data-streaming="true"></div><button data-testid="stop-button"></button>' +
      '</div></section></div></main>';
    const source = vi.spyOn(HTMLImageElement.prototype, 'currentSrc', 'get');
    expect(excludedMessage(document.querySelector('time')!)).toBe(true);
    for (const images of [false, true]) {
      const page = readAiPage(document, url, 'live', images);
      expect(page?.turns).toEqual([
        {role: 'user', text: 'Question'}, {role: 'assistant', text: 'Answer'},
      ]);
      expect(page?.incomplete).toBe(false);
    }
    expect(source).not.toHaveBeenCalled();
  });

  it('keeps the current answer and image when an inactive sibling has a preview', () => {
    document.body.innerHTML = '<main><div class="ds-user-message">Question</div>' +
      '<div class="ds-assistant-message" data-message-id="fixture-a" data-created-at="1700000000">' +
      '<div data-transcript-hidden="true"><img></div>' +
      '<div data-session-switch-state="ready" data-surface-pane-active="true">Answer<img></div>' +
      '</div></main>';
    const stale = vi.spyOn(document.querySelector('img')!, 'currentSrc', 'get');
    expect(readAiPage(document, url, 'live', true)?.turns[1]).toEqual({
      role: 'assistant', id: 'fixture-a', text: 'Answer[图片 1]', attachments: 1, at: 1700000000000, time_source: 'dom',
    });
    expect(stale).not.toHaveBeenCalled();
  });
});
