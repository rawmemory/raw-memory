import { invalidateLeads } from '../observations';
import type { EventSpool } from '../spool';
import { parseSettings } from '../types';
import { damaged, READER_ID, WEB_ORIGINS, readerSettings } from './policy';

const excluded = ['http://localhost/*', 'https://localhost/*', 'http://127.0.0.1/*', 'https://127.0.0.1/*'];

export async function hasReaderAccess() {
  return chrome.permissions.contains({ origins: WEB_ORIGINS }).catch(() => false);
}

// Serialize configuration writes, including revocation from the browser UI.
let actions: Promise<unknown> = Promise.resolve();
export function changeReader<T>(operation: () => Promise<T>) {
  const pending = actions.then(operation);
  actions = pending.catch(() => {});
  return pending;
}

async function registered() {
  return (await chrome.scripting.getRegisteredContentScripts({ ids: [READER_ID] })).length > 0;
}

async function removeRegistration() {
  if (await registered()) await chrome.scripting.unregisterContentScripts({ ids: [READER_ID] });
}

function removeAllContextMenus(): Promise<void> {
  return new Promise<void>((resolve, reject) => {
    let settled = false;
    const done = () => {
      if (settled) return;
      settled = true;
      resolve();
    };
    const fail = (err: unknown) => {
      if (settled) return;
      settled = true;
      reject(err);
    };
    const maybePromise = (
      chrome.contextMenus.removeAll as unknown as (cb?: () => void) => Promise<void> | undefined
    )(() => {
      void chrome.runtime?.lastError;
      done();
    });
    if (maybePromise && typeof maybePromise.then === 'function') {
      maybePromise.then(done, fail);
    }
  });
}

export function readerController(key: string, spool: EventSpool, menus: () => Promise<void>) {
  async function read() {
    return (await chrome.storage.local.get(key))[key];
  }

  async function persist(value: unknown, next: unknown) {
    const bad = damaged(value) && !(value as { readerRepair?: boolean } | null)?.readerRepair;
    const backup = bad ? { [key + '.corrupt-' + Date.now()]: value } : {};
    await chrome.storage.local.set({ ...backup, [key]: next });
  }

  async function forgetVisits() {
    invalidateLeads();
    await Promise.all([spool.clear(), chrome.storage.session.clear()]);
  }

  async function revoke(release: boolean, repair = false) {
    // Even if storage is full, try all independent ways to stop collection.
    try {
      const raw = await read();
      const stopped = {
        ...readerSettings(raw, false),
        ...(damaged(raw) && !repair && { readerRepair: true }),
      };
      try { await persist(raw, stopped); }
      catch {
        // A corrupt snapshot may need more space for its backup.
        await spool.clear();
        await persist(raw, stopped);
      }
    } finally {
      const cleanup = [forgetVisits(), removeRegistration(), removeAllContextMenus()];
      if (release) cleanup.push(chrome.permissions.remove({ origins: WEB_ORIGINS }).then(() => {}));
      const results = await Promise.allSettled(cleanup);
      if (results.some(r => r.status === 'rejected')) throw new Error('Reader cleanup incomplete');
    }
  }

  async function activate() {
    if (!await registered()) {
      await chrome.scripting.registerContentScripts([{
        id: READER_ID, matches: WEB_ORIGINS, excludeMatches: excluded,
        js: ['content.js'], runAt: 'document_idle', allFrames: false, persistAcrossSessions: true,
      }]);
    }
    if (!await hasReaderAccess()) throw new Error('Site access was removed');
    await menus();
  }

  return {
    // Chrome may have stopped the worker before a permission-removal
    // notification. Retire the old grant before we show a new opt-in.
    reconcileAccess: () => changeReader(async () => {
      if (!await hasReaderAccess() && readerSettings(await read(), true).enabled) await revoke(false);
    }),
    start: () => changeReader(async () => {
      const raw = await read();
      const web = await hasReaderAccess();
      if (!readerSettings(raw, web).enabled) {
        if (raw !== undefined || web || await registered()) await revoke(web);
        return;
      }
      try { await activate(); } catch { await revoke(true); }
    }),
    enable: (options: { feed?: boolean; links?: boolean; share?: boolean }) => changeReader(async () => {
      const raw = await read();
      if (!await hasReaderAccess() || readerSettings(raw, true).enabled) return false;
      const prior = parseSettings(raw);
      if (!prior || damaged(raw)) {
        await revoke(true);
        return false;
      }
      const next = readerSettings({
        enabled: true, readerSession: crypto.randomUUID(), readerDisclosure: 1,
        blockedDomains: prior.blockedDomains, trackFeed: options.feed === true,
        trackLinks: options.links === true, readerShare: options.share === true,
      }, true);
      try {
        if (!next.enabled) throw new Error('Invalid reading scope');
        await forgetVisits();
        await persist(raw, next);
        await activate();
        return true;
      } catch {
        await revoke(true);
        return false;
      }
    }),
    repair: () => changeReader(async () => {
      if (!damaged(await read())) return false;
      await revoke(true, true);
      return true;
    }),
    disable: (release = true) => changeReader(() => revoke(release)),
  };
}
