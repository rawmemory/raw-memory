/** Desktop-only content entry point. Keeps AI site observers, history readers,
 * and third-party site selectors completely out of the store reader graph. */
import { aiSite } from './ai_routes';
import { monitorAiPage } from './ai_observer';
import { bindHistoryReader } from './ai_history_content';
import { beginNoteFeedback } from './note_feedback';
import { handleBlindFillMessage } from './blind_fill_message';

if (typeof chrome !== 'undefined' && aiSite(location.href)) {
  let aiStatus: ReturnType<typeof monitorAiPage> | undefined;
  if (chrome.runtime?.onMessage) {
    chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
      if (msg?.type === 'APPLY_BLIND_FILL') {
        return handleBlindFillMessage(msg, sender, sendResponse);
      }
      // Only answer commands owned by this listener. A synchronous catch-all
      // would preempt the dedicated history and optional manual readers.
      if (!['GET_PAGE_STATUS', 'CAPTURE_NOW', 'MARK_NOTE', 'CLIP_SELECTION'].includes(msg?.type)) return false;
      // Never downgrade an AI conversation to a generic Note or excerpt.
      if ((msg?.type === 'MARK_NOTE' || msg?.type === 'CLIP_SELECTION') &&
          msg.pageUrl === location.href && !chrome.extension?.inIncognitoContext) {
        beginNoteFeedback().fail('此页仅支持通过「AI 对话」保存');
      }
      sendResponse(msg?.type === 'GET_PAGE_STATUS'
        ? { url: location.href, aiStatus: aiStatus?.() }
        : { ok: false, reason: 'ai_conversation' });
      return true;
    });
  }
  if (typeof chrome.runtime?.sendMessage === 'function') {
    bindHistoryReader();
    aiStatus = monitorAiPage();
  }
} else {
  void import('./content');
}
