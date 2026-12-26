import { fillFieldsInDocument } from './blind_fill';

export function handleBlindFillMessage(
  msg: Record<string, unknown>,
  sender: chrome.runtime.MessageSender,
  sendResponse: (response?: unknown) => void,
): boolean {
  // Navigation can also finish after the worker's last tab check.
  const boundOrigin = typeof msg.boundOrigin === 'string'
    ? msg.boundOrigin
    : (typeof msg.expectedOrigin === 'string' ? msg.expectedOrigin : '');
  const expectedOrigin = typeof msg.expectedOrigin === 'string' ? msg.expectedOrigin : boundOrigin;
  if (window.top !== window || sender.id !== chrome.runtime.id ||
      document.hidden || !boundOrigin || boundOrigin !== location.origin || expectedOrigin !== location.origin) {
    sendResponse(null);
    return true;
  }
  const fields = (msg.fields && typeof msg.fields === 'object') ? (msg.fields as Record<string, unknown>) : {};
  const selMap = (msg.selectorMap && typeof msg.selectorMap === 'object') ? (msg.selectorMap as Record<string, string>) : {};
  const res = fillFieldsInDocument(document, fields, selMap);
  sendResponse(res);
  return true;
}
