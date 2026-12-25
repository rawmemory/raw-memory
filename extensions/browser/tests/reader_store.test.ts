import { afterEach, expect, it, vi } from 'vitest';
import { EventSpool, SPOOL_STORAGE_KEY } from '../src/spool';
import { readerController } from '../src/store/controller';
import { activeReader, readerPopup, readerSettings, readerVisibility, WEB_ORIGINS } from '../src/store/policy';
import type { BrowserRawEvent } from '../src/types';

const key = 'config';
const session = 'aaaaaaaa-1234-4567-8888-123456789abc';
const valid = {
  enabled: true, readerSession: session, readerDisclosure: 1, trackFeed: false,
  trackLinks: false, blockedDomains: ['blocked.example'], readerShare: false,
};

function fixture(initial?: unknown) {
  const state = { web: true, script: false, menu: false, registrations: 0, failScript: false };
  const local: Record<string, unknown> = { [key]: initial };
  const storage = {
    get: async (k: string) => local[k],
    set: async (k: string, value: unknown) => { local[k] = value; },
  };
  const spool = new EventSpool(storage);
  const clear = vi.fn(async () => {});
  const add = vi.fn(async () => { state.menu = true; });
  vi.stubGlobal('chrome', {
    runtime: { id: 'reader', getURL: (path: string) => 'chrome-extension://reader/' + path },
    storage: {
      local: {
        get: async (k: string) => ({ [k]: local[k] }),
        set: async (record: Record<string, unknown>) => { Object.assign(local, record); },
      },
      session: { clear },
    },
    permissions: {
      contains: async () => state.web,
      remove: async () => { state.web = false; return true; },
    },
    scripting: {
      getRegisteredContentScripts: async () => state.script ? [{}] : [],
      unregisterContentScripts: async () => { state.script = false; },
      registerContentScripts: async ([cfg]: chrome.scripting.RegisteredContentScript[]) => {
        if (state.failScript) throw new Error('registration failed');
        expect(cfg.matches).toEqual(WEB_ORIGINS);
        expect(cfg.js).toEqual(['content.js']);
        expect(cfg.allFrames).toBe(false);
        state.script = true;
        state.registrations++;
      },
    },
    contextMenus: { removeAll: async () => { state.menu = false; } },
  });
  return { state, local, clear, add, spool, control: readerController(key, spool, add) };
}

afterEach(() => vi.unstubAllGlobals());

it('does not infer a disclosure decision from host access, a desktop toggle or damaged storage', () => {
  for (const raw of [undefined, null, {}, { enabled: true }, { ...valid, readerSession: '-'.repeat(36) },
    { ...valid, blockedDomains: undefined }, { ...valid, readerShare: 1 }, { ...valid, readerDisclosure: 2 }]) {
    expect(readerSettings(raw, true).enabled).toBe(false);
  }
  expect(readerSettings(valid, false).enabled).toBe(false);
  expect(readerSettings({ ...valid, ownerToken: 'ignored', hubUrl: 'https://ignored.example' }, true))
    .toMatchObject({ enabled: true, ownerToken: '', hubUrl: 'http://127.0.0.1:8765', trackLinks: false });
});

it('only allows consent in the reader popup, never a content script or private window', () => {
  fixture();
  const popup = { id: 'reader', url: 'chrome-extension://reader/popup.html' };
  expect(readerPopup(popup)).toBe(true);
  for (const other of [{ url: 'https://page.example/' }, { frameId: 1 }, { id: 'other' },
    { tab: { incognito: true } as chrome.tabs.Tab }]) {
    expect(readerPopup({ ...popup, ...other })).toBe(false);
  }
});

it('registers once after consent, restores after restart and erases queued records on stop', async () => {
  const { state, control, local, clear } = fixture();
  state.web = false;
  await control.start();
  expect(await control.enable({})).toBe(false);
  expect(state.registrations).toBe(0);
  state.web = true;
  expect(await control.enable({})).toBe(true);
  const active = readerSettings(local[key], state.web);
  expect(active).toMatchObject({ enabled: true, trackFeed: false, trackLinks: false, readerShare: false });
  local[SPOOL_STORAGE_KEY] = [{ kind: 'excerpt' }];
  await control.start();
  expect(local[SPOOL_STORAGE_KEY]).toHaveLength(1);
  expect(state).toMatchObject({ script: true, menu: true, registrations: 1 });
  await control.disable();
  expect(state).toMatchObject({ script: false, web: false, menu: false });
  expect(local[SPOOL_STORAGE_KEY]).toEqual([]);
  expect(clear).toHaveBeenCalled();
  state.web = true;
  expect(await control.enable({ share: true })).toBe(true);
  expect(readerSettings(local[key], true).readerSession).not.toEqual(active.readerSession);
  expect(readerSettings(local[key], true).readerShare).toBe(true);
});

it('drops site permissions on registration failure and keeps site exclusions', async () => {
  const { control, state, local } = fixture({ ...valid, enabled: false });
  state.failScript = true;
  expect(await control.enable({})).toBe(false);
  expect(state).toMatchObject({ script: false, menu: false, web: false });
  expect(readerSettings(local[key], true)).toMatchObject({ enabled: false, blockedDomains: ['blocked.example'] });
});

it('a lost site permission stops existing capture, even when the browser restarts', async () => {
  const { control, state, local } = fixture(valid);
  state.web = false;
  state.script = true;
  local[SPOOL_STORAGE_KEY] = [{ kind: 'page_read' }];
  await control.start();
  expect(local[SPOOL_STORAGE_KEY]).toEqual([]);
  expect(state.script).toBe(false);
  state.web = true;
  await control.start();
  expect(state.script).toBe(false);
  expect(readerSettings(local[key], true).blockedDomains).toEqual(valid.blockedDomains);
});

it('backs up a damaged block list once and requires an explicit reset before reuse', async () => {
  const corrupt = { ...valid, blockedDomains: 'damaged' };
  const { control, local, state } = fixture(corrupt);
  await control.start();
  await control.start();
  state.web = true;
  expect(await control.enable({})).toBe(false);
  const backups = Object.keys(local).filter(k => k.startsWith(key + '.corrupt-'));
  expect(backups).toHaveLength(1);
  expect(local[backups[0]]).toEqual(corrupt);
  expect(state.web).toBe(false);
  expect(readerSettings(local[key], true).enabled).toBe(false);
  expect(await control.repair()).toBe(true);
  expect(readerSettings(local[key], true).enabled).toBe(false);
  state.web = true;
  expect(await control.enable({})).toBe(true);
  expect(await control.repair()).toBe(false);
  expect(local[backups[0]]).toEqual(corrupt);
});

it('restricts all default deliveries and never widens a source protection when sharing is selected', () => {
  const event = { privacy: { tier: 'shareable', pii_tags: ['protected'] } } as BrowserRawEvent;
  readerVisibility(event, readerSettings(valid, true));
  expect(event.privacy).toEqual({ tier: 'local_only', pii_tags: ['protected'] });
  readerVisibility(event, readerSettings({ ...valid, readerShare: true }, true));
  expect(event.privacy?.tier).toBe('local_only');
  event.privacy!.tier = 'redacted';
  readerVisibility(event, readerSettings(valid, true));
  expect(event.privacy?.tier).toBe('redacted');
});

it('rejects old document callbacks even after a second opt-in', async () => {
  const { control, local, state } = fixture(valid);
  expect(activeReader(readerSettings(local[key], true), false, session)).toBe(true);
  await control.disable();
  state.web = true;
  expect(await control.enable({ share: true })).toBe(true);
  const next = readerSettings(local[key], true);
  expect(activeReader(next, false, session)).toBe(false);
  expect(activeReader(next, false)).toBe(false);
  expect(activeReader(next, false, next.readerSession)).toBe(true);
});

it('clears the pending queue when disable follows delayed menu registration', async () => {
  const { add, control, local, state } = fixture();
  let resume!: () => void;
  const gate = new Promise<void>(done => { resume = done; });
  add.mockImplementationOnce(async () => { await gate; state.menu = true; });
  const enabled = control.enable({});
  const stopped = control.disable();
  resume();
  expect(await enabled).toBe(true);
  await stopped;
  expect(state).toMatchObject({ script: false, menu: false, web: false });
  expect(local[SPOOL_STORAGE_KEY]).toEqual([]);
});

it('retries the disabled record after freeing space, never drops the corrupt backup', async () => {
  const bad = { ...valid, blockedDomains: [null] };
  const { control, local, state } = fixture(bad);
  local[SPOOL_STORAGE_KEY] = [{ kind: 'page_read' }];
  const write = chrome.storage.local.set;
  chrome.storage.local.set = vi.fn(async (record: Record<string, unknown>) => {
    if ((local[SPOOL_STORAGE_KEY] as unknown[]).length) throw new Error('quota');
    Object.assign(local, record);
  }) as typeof write;
  await control.start();
  const backup = Object.keys(local).filter(k => k.startsWith(key + '.corrupt-'));
  expect(backup).toHaveLength(1);
  expect(local[backup[0]]).toEqual(bad);
  expect(local[key]).toMatchObject({ enabled: false, readerRepair: true });
  expect(local[SPOOL_STORAGE_KEY]).toEqual([]);
  expect(state.web).toBe(false);
});

it('supports callback-only chrome.contextMenus.removeAll (Chrome 120-122) during revoke', async () => {
  const { control, state } = fixture(valid);
  state.menu = true;
  let callbackInvoked = false;
  chrome.contextMenus.removeAll = ((cb?: () => void) => {
    state.menu = false;
    callbackInvoked = true;
    cb?.();
    return undefined as unknown as Promise<void>;
  }) as typeof chrome.contextMenus.removeAll;
  await control.disable();
  expect(callbackInvoked).toBe(true);
  expect(state.menu).toBe(false);
});

it('retires a stale consent scope before showing opt-in after a missed permission change', async () => {
  const { state, control, local, spool } = fixture({ ...valid, readerShare: true });
  state.web = false;
  local[SPOOL_STORAGE_KEY] = [{ kind: 'excerpt' }];
  local[SPOOL_STORAGE_KEY + '_lost'] = 4;
  await control.reconcileAccess();
  expect(readerSettings(local[key], true).enabled).toBe(false);
  expect(await spool.list()).toEqual([]);
  expect(await spool.lost()).toBe(0);
  state.web = true;
  expect(await control.enable({})).toBe(true);
  const next = readerSettings(local[key], true);
  expect(next.readerShare).toBe(false);
  expect(next.readerSession).not.toBe(session);
});
