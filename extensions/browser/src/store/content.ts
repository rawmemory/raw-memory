import { readerTab } from './policy';

// A persisted registration may outlive a permission change, an upgrade, or
// damaged storage. Do not even initialize the page reader without a fresh check.
void chrome.runtime.sendMessage({ type: 'READER_STATE' }).then(result => {
  if (result?.enabled === true && result.readerSession) {
    readerTab.session = result.readerSession;
    return import('../content');
  }
}).catch(() => {});
