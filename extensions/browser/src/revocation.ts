import type { BrowserRawEvent } from './types';

// Worker-only. Never mix this installation's delete capability into settings,
// event payloads, sync storage, URLs or messages to a page or popup.
const TOKEN = 'raw_memory_mv3_revoke_token_v1';
const OWNERS = 'raw_memory_mv3_undo_owners_v1';
const MAX_TABS = 256;
const MAX_PER_TAB = 64;

export function reversible(event: BrowserRawEvent): boolean {
  return event.source === 'browser' && event.provenance.connector === 'browser-mv3' &&
    ['excerpt', 'content_note', 'page_pin'].includes(event.kind);
}

let protectedStorage: Promise<void> | undefined;

export function protectStorage(): Promise<void> {
  if (!protectedStorage) {
    protectedStorage = chrome.storage.local.setAccessLevel({ accessLevel: 'TRUSTED_CONTEXTS' })
      .catch(error => { protectedStorage = undefined; throw error; });
  }
  return protectedStorage;
}

async function loadToken(): Promise<string> {
  await protectStorage();
  const old = (await chrome.storage.local.get(TOKEN))[TOKEN];
  if (old !== undefined) {
    if (typeof old === 'string' && /^[0-9a-f]{64}$/.test(old)) return old;
    throw new Error('Invalid browser undo identity');
  }
  const bytes = crypto.getRandomValues(new Uint8Array(32));
  const token = Array.from(bytes, n => n.toString(16).padStart(2, '0')).join('');
  await chrome.storage.local.set({ [TOKEN]: token });
  return token;
}

let identity: Promise<string> | undefined;

export async function undoHeaders(): Promise<Record<string, string>> {
  // Older runtimes cannot safely store the capability. Use their existing
  // pairing path, and don't mint a key accessible to content scripts.
  if (!globalThis.chrome?.storage?.local?.setAccessLevel) return {};
  identity ??= loadToken().catch(error => { identity = undefined; throw error; });
  return { 'X-RawMemory-Revoke-Token': await identity };
}

// A worker may sleep while a toast is still actionable. Session storage is
// cleared by Chrome at browser exit and is private to trusted contexts.
// Never persist full URLs, titles, selections or any other page contents.
type Owner = { tab: number; id: string; origin: string; document?: string; endpoint?: string };
let serial = Promise.resolve();

function withOwners(fn: (owners: Owner[]) => Owner[] | boolean): Promise<boolean> {
  const operation = serial.then(async () => {
    const area = chrome.storage.session;
    const stored = (await area.get(OWNERS))[OWNERS];
    const result = fn(Array.isArray(stored) ? stored : []);
    if (typeof result === 'boolean') return result;
    if (result.length) await area.set({ [OWNERS]: result });
    else await area.remove(OWNERS);
    return true;
  }).catch(() => false);
  serial = operation.then(() => {});
  return operation;
}

export async function recordTabSourceId(
  event: BrowserRawEvent, sender: chrome.runtime.MessageSender, origin: string,
): Promise<void> {
  const tab = sender.tab?.id;
  const id = event.provenance.source_id;
  if (!reversible(event) || tab === undefined || !origin || !/^mv3:[\w:#.-]{1,220}$/.test(id)) return;
  await withOwners(owners => {
    // An acknowledgement for an existing source does not transfer ownership.
    if (owners.some(item => item.id === id && (item.tab !== tab || item.origin !== origin ||
        (item.document && item.document !== sender.documentId)))) return false;
    const others = owners.filter(item => item.tab !== tab);
    const tabs = new Set(others.map(item => item.tab));
    if (tabs.size >= MAX_TABS) tabs.delete(others[0].tab);
    const same = owners.filter(item => item.tab === tab && item.id !== id);
    return [...others.filter(item => tabs.has(item.tab)), ...same.slice(1 - MAX_PER_TAB),
      { tab, id, origin, ...(sender.documentId && { document: sender.documentId }) }];
  });
}

// A retry may have landed on the second built-in endpoint while the first
// was offline. Bind the receipt to its delivery so a later 403 never has to
// trigger a second privileged request. Only retain the built-in endpoint.
export async function rememberRetryDestination(events: BrowserRawEvent[], endpoint: string) {
  if (endpoint !== 'http://127.0.0.1:8765' && endpoint !== 'http://127.0.0.1:8741') return;
  const ids = new Set(events.filter(reversible).map(e => e.provenance.source_id));
  if (!ids.size) return;
  await withOwners(owners => {
    if (!owners.some(o => ids.has(o.id))) return false;
    return owners.map(o => ids.has(o.id) ? { ...o, endpoint } : o);
  });
}

export async function retryDestination(id: string): Promise<string | undefined> {
  let endpoint: string | undefined;
  await withOwners(owners => {
    endpoint = owners.find(o => o.id === id)?.endpoint;
    return false;
  });
  return endpoint;
}

export function ownsTabSourceId(sender: chrome.runtime.MessageSender, id: string, origin: string) {
  return withOwners(owners => owners.some(item =>
    item.tab === sender.tab?.id && item.id === id && item.origin === origin &&
    (!item.document || item.document === sender.documentId)));
}

export function releaseTabSourceId(tab: number | undefined, id?: string) {
  if (tab === undefined) return;
  return withOwners(owners => {
    const remaining = owners.filter(item => item.tab !== tab || (!!id && item.id !== id));
    return remaining.length !== owners.length && remaining;
  });
}
