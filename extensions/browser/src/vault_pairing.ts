/**
 * MV3 Service-Worker-resilient Vault extension pairing state store.
 *
 * Chrome MV3 terminates idle Service Workers after ~30 seconds, wiping module globals and
 * `setTimeout` handles. Persisting pending pair requests in `chrome.storage.local` guarantees
 * that once the user approves pairing in Workbench (even after Touch ID / passphrase unlock),
 * the extension reliably claims its `extension_token` across alarms, popup opens, or blind-fill polls.
 */

import { isLocalHub } from './local_hub';
import type { KeyValueStorage } from './spool';
import { isLocalHubUrl, isSafeLocalHubPageUrl } from './types';

export const PENDING_PAIR_STORAGE_KEY = 'context_hub_vault_pending_pair_v1';
export const VAULT_PAIR_CLAIM_TIMEOUT_MS = 3_000;

function timeoutSignal(ms: number): AbortSignal | undefined {
  return typeof AbortSignal !== 'undefined' && typeof AbortSignal.timeout === 'function'
    ? AbortSignal.timeout(ms)
    : undefined;
}

export interface PendingPairState {
  pairId: string;
  baseUrl: string;
  approveUrl: string;
  expiresAt: number;
}

export interface ClaimPairResult {
  ok: boolean;
  status: 'none' | 'expired' | 'paired' | 'pending' | 'rejected' | 'offline';
  error?: string;
}

export class VaultPairingStore {
  private readonly storage: KeyValueStorage;

  constructor(storage: KeyValueStorage) {
    this.storage = storage;
  }

  async load(now = Date.now()): Promise<PendingPairState | null> {
    const raw = await this.storage.get(PENDING_PAIR_STORAGE_KEY);
    if (!raw || typeof raw !== 'object') {
      return null;
    }
    const rec = raw as Record<string, unknown>;
    const pairId = typeof rec.pairId === 'string' ? rec.pairId.trim() : '';
    const baseUrl = typeof rec.baseUrl === 'string' ? rec.baseUrl.trim().replace(/\/$/, '') : '';
    const expiresAt = typeof rec.expiresAt === 'number' ? rec.expiresAt : 0;
    if (!pairId || !baseUrl || !isLocalHub(baseUrl) || !Number.isFinite(expiresAt)) {
      await this.clear();
      return null;
    }
    if (now > expiresAt) {
      await this.clear();
      return null;
    }
    return {
      pairId,
      baseUrl,
      approveUrl: `${baseUrl}/#/vault?pair=${encodeURIComponent(pairId)}`,
      expiresAt,
    };
  }

  async save(state: PendingPairState): Promise<void> {
    const pairId = state.pairId.trim();
    const baseUrl = state.baseUrl.trim().replace(/\/$/, '');
    const approveUrl = state.approveUrl.trim();
    if (!pairId || !isLocalHubUrl(baseUrl) || (approveUrl && !isSafeLocalHubPageUrl(approveUrl))) {
      await this.clear();
      return;
    }
    await this.storage.set(PENDING_PAIR_STORAGE_KEY, {
      ...state,
      pairId,
      baseUrl,
      approveUrl: `${baseUrl}/#/vault?pair=${encodeURIComponent(pairId)}`,
    });
  }

  async clear(): Promise<void> {
    await this.storage.set(PENDING_PAIR_STORAGE_KEY, null);
  }

  async claim(opts: {
    onPaired: (extensionToken: string) => Promise<void>;
    fetchFn?: typeof fetch;
    now?: number;
  }): Promise<ClaimPairResult> {
    const now = opts.now ?? Date.now();
    const raw = await this.storage.get(PENDING_PAIR_STORAGE_KEY);
    if (!raw || typeof raw !== 'object') {
      return { ok: false, status: 'none' };
    }
    const rec = raw as Record<string, unknown>;
    const expiresAt = typeof rec.expiresAt === 'number' ? rec.expiresAt : 0;
    if (now > expiresAt) {
      await this.clear();
      return { ok: false, status: 'expired', error: '配对请求已过期，请重新点击授权' };
    }
    const state = await this.load(now);
    if (!state) {
      return { ok: false, status: 'none' };
    }
    if (!isLocalHubUrl(state.baseUrl)) {
      await this.clear();
      return { ok: false, status: 'rejected', error: 'Invalid local hub URL' };
    }

    const doFetch = opts.fetchFn ?? fetch;
    try {
      const signal = timeoutSignal(VAULT_PAIR_CLAIM_TIMEOUT_MS);
      const resp = await doFetch(`${state.baseUrl}/api/vault/extension/pair/claim`, {
        method: 'POST', redirect: 'error', credentials: 'omit',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ pair_id: state.pairId }),
        ...(signal ? { signal } : {}),
      });
      const data = (await resp.json().catch(() => ({}))) as {
        ok?: boolean;
        status?: string;
        extension_token?: string;
        detail?: string;
      };
      if (resp.ok && data.status === 'paired' && data.extension_token) {
        await opts.onPaired(data.extension_token);
        await this.clear();
        return { ok: true, status: 'paired' };
      }
      if (resp.ok && data.status === 'pending') {
        return { ok: true, status: 'pending' };
      }
      await this.clear();
      return {
        ok: false,
        status: 'rejected',
        error: data.detail || `配对未通过 (HTTP ${resp.status})`,
      };
    } catch {
      return { ok: false, status: 'offline', error: '本地 Raw Memory 服务暂不可达' };
    }
  }
}
