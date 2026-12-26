import { context, metadataOrigin, META_EVENT, targets } from './ai_metadata_dom';
import { projectOrder, projectTimes } from './ai_metadata_react';

/** Static MAIN-world content script. Inert on page load. No browser privileges,
 * persistence, network access, arbitrary selectors or page-provided commands. */
if (window.top === window && metadataOrigin(location.origin)) {
  let busy = false;
  window.addEventListener(META_EVENT, event => {
    const key: unknown = (event as CustomEvent<unknown>).detail;
    if (event.target !== event.currentTarget || typeof key !== 'string' ||
        !/^[mso][a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/.test(key)) return;
    event.stopImmediatePropagation();
    if (busy) return;
    busy = true;
    try {
      const kind = key.startsWith('m') ? 'm' : key.startsWith('o') ? 'o' : 's';
      const scope = context(document,kind);
      if (!scope) return;
      const rows = targets(document,kind);
      if (!rows.length || rows.length > 20000) return;
      const data = kind === 'o' ? projectOrder(rows,scope) : projectTimes(rows,scope);
      if (!data) return;
      const detail = JSON.stringify(data);
      window.dispatchEvent(new CustomEvent(META_EVENT + ':' + key,{detail}));
    } catch {
      // Missing or unrecognized rendering state is normal during navigation.
    } finally { busy=false; }
  },true);
}
