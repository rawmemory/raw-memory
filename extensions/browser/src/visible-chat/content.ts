/** This entry point is included only in the manual desktop package. */
import { permits, fromPopup } from './gate';
import { readAiPage } from './sites';

const documentKey = crypto.randomUUID();

async function allowed(url: string) {
  const config = await chrome.runtime.sendMessage({ type: 'GET_CONFIG' });
  return !!config?.settings && !config.incognito && permits(url, config.settings);
}

function sameDocument(url: string): boolean {
  return self === top && !chrome.extension.inIncognitoContext && document.visibilityState === 'visible'
    && location.href === url && document.readyState === 'complete';
}

async function read(url: string) {
  if (!sameDocument(url) || !await allowed(url) || !sameDocument(url)) return null;
  const page = readAiPage(document, url);
  if (!page) return { error: 'unavailable' };
  if (page.turns.some(t => t.pending)) return { error: 'pending' };
  if (!await allowed(url) || !sameDocument(url)) return null;
  return { documentKey, page };
}

chrome.runtime.onMessage.addListener((msg, sender, reply) => {
  if (!fromPopup(msg, sender)) return false;
  void read(msg.url).then(reply, () => reply({ error: 'unavailable' }));
  return true;
});
