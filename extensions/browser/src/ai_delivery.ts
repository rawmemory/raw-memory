/** Write-only queue for local AI turns. No extension credentials, arbitrary
 * endpoints, redirects or fallback to an older generic event receiver. */
import { storeQueue } from './queue_storage';
import { validReceipt } from './ai_receipt';
import { validRenderedKey } from './ai_rendered_keys';
import { aiSession, aiSite, AI_HOSTS, siteEnabled } from './ai_routes';
import type { AiBatch } from './ai_observer';
import { isAiDomainBlocked } from './sanitizer';
import { LOCAL_HUB, isLocalHubUrl, type ExtensionSettings } from './types';

const KEY = 'raw_ai_local_queue_v1';
const QUEUE_CORRUPT = 'raw_ai_local_queue_v1.corrupt';
const LIMIT = 6_000_000;
type Settings = () => Promise<ExtensionSettings>;
const HEALTH = 'raw_ai_delivery_health_v1';
const HEALTH_CORRUPT = 'raw_ai_delivery_health_v1.corrupt';
const MAX_CORRUPT_BYTES = 16384;
const STOPPED = 'raw_ai_discard_v1';
type Item = {id: string; batch: AiBatch; base?: string; rejected?: true; lastSeen?: number};
type Health = {issue?: string; lastAckAt?: number; filtered?: number; writeFailedAt?: number};
let writes: Promise<unknown> = Promise.resolve();
let active: Promise<void> | undefined;
let again = false;
let manual = false;
let policyRevision = 0;
let storageError = false;
const inFlight = new Set<string>();
const discard = new Set<string>();
const target = (cfg: ExtensionSettings) => cfg.hubUrl.trim().replace(/\/$/, '');
const isLoopbackBase = (raw: unknown): raw is string =>
  typeof raw === 'string' && LOCAL_HUB.test(raw) && isLocalHubUrl(raw);
const serial = <T>(fn: () => Promise<T>) => {
  const step = writes.then(fn, fn);
  writes = step.catch(() => {});
  return step;
};

function corruptDiagnostic(raw: unknown, redactTranscripts: boolean) {
  const type = raw === null ? 'null' : Array.isArray(raw) ? 'array' : typeof raw;
  let serialized = '';
  try { serialized = JSON.stringify(raw) ?? ''; } catch { serialized = ''; }
  const summary = {
    quarantinedAt: Date.now(),
    type,
    ...(Array.isArray(raw) ? { length: raw.length } : {}),
    bytes: serialized.length,
  };
  if (redactTranscripts) {
    // Never retain potentially revoked conversation text/images in a diagnostic slot.
    if (raw === null || typeof raw !== 'object') {
      return { ...summary, sample: serialized.slice(0, 256) };
    }
    return summary;
  }
  if (serialized && serialized.length <= MAX_CORRUPT_BYTES) {
    return { ...summary, value: raw };
  }
  return { ...summary, truncated: true };
}

const paused = new Set<string>();

export function acceptsAiBatch(batch: AiBatch, sender: chrome.runtime.MessageSender, cfg: ExtensionSettings) {
  const tab = sender.tab;
  if (!tab?.url || !sender.url || sender.frameId !== 0 || tab.incognito ||
      (sender.documentLifecycle && sender.documentLifecycle !== 'active')) return false;
  try {
    const origin = new URL(tab.url);
    if (origin.origin !== new URL(sender.url).origin || !siteEnabled(tab.url, cfg)) return false;
    if (sender.url !== tab.url && (!sender.documentId || sender.documentLifecycle !== 'active')) return false;
    return Boolean(batch && !('history' in batch) && batch.host === origin.hostname && batch.provider === aiSite(tab.url)
      && batch.session && batch.session === aiSession(tab.url)
      && Number.isSafeInteger(batch.observed_at) && batch.observed_at > 0
      && Array.isArray(batch.turns) && batch.turns.length > 0 && batch.turns.length <= 24
      && batch.turns.every(t => (t.role === 'user' || t.role === 'assistant') &&
          (t.rendered_key === undefined || (t.id === undefined && t.pair === undefined &&
            t.rendered_index === undefined && validRenderedKey(batch.provider, batch.host, t.rendered_key))) &&
          (t.rendered_index === undefined || (batch.provider === 'yuanbao' && !t.id && !t.pair &&
            Number.isInteger(t.rendered_index) && t.rendered_index === t.index && t.index >= 0 && t.index <= 10_000_000)) &&
          (t.images === undefined || (cfg.aiImages === true && Array.isArray(t.images))) &&
          typeof t.text === 'string' && t.text.trim() && t.text.length <= 60000 && !('pending' in t)));
  } catch { return false; }
}

async function read(): Promise<Item[]> {
  const raw = (await chrome.storage.local.get(KEY))[KEY];
  if (raw === undefined) return [];
  const ids = new Set<string>();
  if (!Array.isArray(raw)) throw new Error('Unreadable AI queue');
  for (const item of raw) {
    const b: AiBatch = item?.batch;
    if (!item?.id || typeof item.id !== 'string' || ids.has(item.id) ||
        (item.base !== undefined && !isLoopbackBase(item.base)) ||
        (item.rejected !== undefined && item.rejected !== true) ||
        !b || 'history' in b || !Object.hasOwn(AI_HOSTS,b.provider) || !AI_HOSTS[b.provider].includes(b.host) ||
        !b.session || !Number.isSafeInteger(b.observed_at) || b.observed_at < 1 ||
        (item.lastSeen !== undefined && (!Number.isSafeInteger(item.lastSeen) || item.lastSeen < b.observed_at)) ||
        !Array.isArray(b.turns) ||
        !b.turns.length || b.turns.length > 24 ||
        b.turns.some(t=>!t || 'pending' in t || typeof t.text !== 'string' ||
          (t.role !== 'user' && t.role !== 'assistant'))) {
      throw new Error('Unreadable AI queue');
    }
    ids.add(item.id);
  }
  return raw;
}

async function health(): Promise<Health> {
  const h = (await chrome.storage.local.get(HEALTH))[HEALTH];
  if (h === undefined) return {};
  if (!h || typeof h !== 'object' || Array.isArray(h) ||
      (h.issue !== undefined && typeof h.issue !== 'string') ||
      [h.lastAckAt,h.filtered,h.writeFailedAt].some(n=>n!==undefined && (!Number.isSafeInteger(n)||n<0))) {
    throw new Error('Unreadable AI delivery status');
  }
  return h;
}

function keep(batch: AiBatch, cfg: ExtensionSettings) {
  return (cfg.aiImages === true || !batch.turns.some(t => t.images !== undefined))
    && !!cfg.aiSites?.includes(batch.provider)
    && AI_HOSTS[batch.provider]?.includes(batch.host)
    && !isAiDomainBlocked('https://' + batch.host + '/', cfg.blockedDomains);
}

export async function aiQueueStatus() {
  try {
    const items = await read();
    const {issue, lastAckAt, filtered, writeFailedAt} = await health();
    const pending = items.reduce((n, i) => n + i.batch.turns.length, 0);
    const oldestPendingAt = items.reduce((t, i) => Math.min(t, i.batch.observed_at), Infinity);
    const rejected = items.reduce((n, i) => n + (i.rejected ? i.batch.turns.length : 0), 0);
    return {
      pending, issue: storageError ? 'storage' : (issue || (rejected ? 'invalid' : '')),
      ...(pending ? {oldestPendingAt} : {}),
      ...(rejected ? {rejected} : {}), ...(lastAckAt ? {lastAckAt} : {}),
      ...(filtered ? {filtered} : {}), ...(writeFailedAt ? {writeFailedAt} : {}),
    };
  } catch { return {pending: 0, issue: 'storage'}; }
}

function post(base: string, init: RequestInit) {
  return fetch(base + '/api/v2/ai-chat/capture', {
    method: 'POST', redirect: 'error', credentials: 'omit', signal: AbortSignal.timeout(10000), ...init,
  });
}

// Use the same write-only handshake for setup and delivery. A generic Hub
// heartbeat on another port says nothing about this extension's approval.
export async function probeAiReceiver(base: string) {
  if (!isLoopbackBase(base)) return 'unsupported';
  try {
    const probe = await post(base, {headers:{'X-RM-AI':'check'}});
    if (probe.status === 423) return 'paused';
    if (probe.status === 403) {
      const reason = await probe.json().catch(() => null);
      return reason?.detail === 'AI chat capture disabled' ? 'disabled' : 'approval';
    }
    if (probe.status === 503) return 'unavailable';
    if (!probe.ok || (await probe.json().catch(() => null))?.ready !== true) return 'unsupported';
    return 'ready';
  } catch { return 'offline'; }
}

type Result = {problem: string} | {rejected: AiBatch['turns']; filtered: number};
async function deliver(base: string, batch: AiBatch, settings: Settings, revision: number, lastSeen?:number): Promise<Result> {
  const state = await probeAiReceiver(base);
  if (state !== 'ready') return {problem:state};
  // Re-check even when a preview was removed and then enabled again during the probe.
  const cfg = await settings();
  if (revision !== policyRevision || !cfg.enabled || !keep(batch, cfg) || base !== target(cfg)) {
    return {problem:'blocked'};
  }
  // Keep the original JSON compatible with receivers that only retain the first observation.
  const headers:Record<string,string>={'Content-Type':'application/json'};
  if (lastSeen !== undefined) headers['X-RM-AI-Last-Observed']=String(lastSeen);
  const response = await post(base, {headers,body:JSON.stringify(batch)});
  if (response.status === 423) return {problem:'paused'};
  if (response.status === 403) return {problem:'blocked'};
  if ([400,409,413,422].includes(response.status)) {
    // The receiver can have committed siblings before a conflict. Retry with
    // the original identities, timestamps and absolute positions. A request
    // failure at any depth leaves the original durable batch for safe replay.
    const mid = Math.floor(batch.turns.length/2);
    if (!mid) return {rejected:batch.turns, filtered:0};
    const left = await deliver(base,{...batch, turns:batch.turns.slice(0,mid)},settings,revision,lastSeen);
    if ('problem' in left) return left;
    const right = await deliver(base,{...batch, turns:batch.turns.slice(mid)},settings,revision,lastSeen);
    if ('problem' in right) return right;
    return {rejected:[...left.rejected,...right.rejected], filtered:left.filtered+right.filtered};
  }
  if (!response.ok) return {problem:'offline'};
  const receipt = await response.json().catch(()=>null);
  if (!validReceipt(receipt,batch.turns.length)) return {problem:'receipt'};
  return {rejected:[], filtered:receipt.filtered};
}

// A quota failure while removing paused observations must not turn the next
// wake into a replay. The fallback contains queue UUIDs only. Never clear a
// fence before the corresponding queue write has succeeded.
async function purgeStopped() {
  const stored = (await chrome.storage.local.get(STOPPED))[STOPPED];
  if (stored !== undefined) {
    if (!Array.isArray(stored) || stored.some(id=>typeof id!=='string')) throw Error('Invalid pause guard');
    for (const id of stored) discard.add(id);
  }
  if (!discard.size) return;
  const rows = (await read()).filter(i=>!discard.has(i.id));
  await chrome.storage.local.set({[KEY]:rows});
  if (stored?.length) await chrome.storage.local.set({[STOPPED]:[]});
  discard.clear();
}

async function problem(issue:string, base?:string) {
  await serial(async()=>{
    // Only remove newly observed rows. Older offline rows predate the pause.
    if (issue==='paused') {
      const rows = await read();
      const dropped = rows.filter(i=>inFlight.has(i.id) && i.base===base);
      for (const item of dropped) discard.add(item.id);
      if (discard.size) {
        try {
          await chrome.storage.local.set({[KEY]:rows.filter(i=>!discard.has(i.id))});
          discard.clear();
        } catch {
          await chrome.storage.local.set({[STOPPED]:[...discard]});
          await purgeStopped();
        }
        for (const item of dropped) paused.add(item.id);
      }
    }
    await chrome.storage.local.set({[HEALTH]:{...await health(),issue}});
  });
}

async function drain(settings: Settings, retryRejected: boolean) {
  await serial(purgeStopped);
  const revision = policyRevision;
  const items = await read();
  if (!items.length) return;
  let issue = '';
  for (const item of items) {
    if (revision !== policyRevision) return;
    if (item.rejected && !retryRejected) continue;
    const cfg = await settings();
    if (!cfg.enabled) return;
    const base = target(cfg);
    if (!isLoopbackBase(base)) return problem('unsupported');
    if (item.base && base !== item.base) { issue='destination'; continue; }
    if (!keep(item.batch,cfg)) { issue='blocked'; continue; }
    const result: Result = await deliver(base,item.batch,settings,revision,item.lastSeen).catch(()=>({problem:'offline'}));
    if ('problem' in result) {
      if (result.problem === 'blocked') { issue='blocked'; continue; }
      return problem(result.problem, base);
    }
    await serial(async()=>{
      const rows = await read();
      const pos = rows.findIndex(row=>row.id===item.id);
      if (pos < 0 || revision !== policyRevision) return;
      // An acknowledgement only covers the interval that was actually sent.
      if (rows[pos].lastSeen !== item.lastSeen || rows[pos].batch.observed_at !== item.batch.observed_at) return;
      const status = await health();
      const retained = result.rejected;
      if (retained.length) {
        rows[pos]={...item,batch:{...item.batch,turns:retained},rejected:true};
      } else rows.splice(pos,1);
      if (retained.length < item.batch.turns.length) status.lastAckAt=Date.now();
      if (result.filtered) status.filtered=(status.filtered||0)+result.filtered;
      status.issue='';
      // Single write: a receipt must never remove an unrelated concurrent append.
      await chrome.storage.local.set({[KEY]:rows,[HEALTH]:status});
      storageError=false;
    });
  }
  if (issue && revision===policyRevision) await problem(issue);
}

export function flushAi(settings: Settings, retryRejected=false): Promise<void> {
  manual ||= retryRejected;
  if (active) {
    again=true;
    return active;
  }
  active=(async()=>{
    try {
      do {
        again=false;
        const retry=manual;
        manual=false;
        await drain(settings,retry);
      } while (again);
    } catch { storageError=true; }
    finally { active=undefined; }
  })();
  return active;
}


// Only coalesce when no later snapshot touched the same turns. In particular
// A -> B -> A while offline must still replay the final A.
function matchingSnapshot(items: Item[], batch: AiBatch, base:string) {
  // Chrome storage can reorder object keys recursively. Array order, including
  // the conversation order and attachments, is still part of the snapshot.
  const snapshot = (b:AiBatch) => JSON.stringify({...b,observed_at:0}, (_,v)=>
    v && typeof v==='object' && !Array.isArray(v)
      ? Object.fromEntries(Object.keys(v).sort().map(k=>[k,v[k]])) : v);
  const signature = snapshot(batch);
  // Native IDs, rendered pairs and weak positions have different scopes.
  // Never infer disjoint edits from window-relative indices.
  for (let i=items.length-1; i>=0; i--) {
    const row=items[i], other=row.batch;
    if ((row.base && row.base!==base) || other.provider!==batch.provider || other.session!==batch.session) continue;
    if (snapshot(other)===signature && (!row.rejected || other.observed_at===batch.observed_at)) return row;
    break;
  }
}

export async function acceptAi(batch: AiBatch, sender: chrome.runtime.MessageSender, settings: Settings) {
  const cfg = await settings();
  if (!acceptsAiBatch(batch, sender, cfg)) return {ok:false};
  const base = target(cfg);
  if (!isLoopbackBase(base)) {
    await problem('unsupported').catch(()=>{storageError=true;});
    return {ok:false};
  }
  const id = crypto.randomUUID();
  try {
    const trackedId = await serial(async (): Promise<string | null> => {
      const next=await settings();
      if (target(next)!==base || !acceptsAiBatch(batch,sender,next)) return null;
      const items=await read();
      const same=matchingSnapshot(items,batch,base);
      if (same) {
        const first=same.batch.observed_at, last=same.lastSeen ?? first;
        if (batch.observed_at>=first && batch.observed_at<=last) return same.id;
        same.lastSeen=Math.max(last,batch.observed_at);
        same.batch.observed_at=Math.min(first,batch.observed_at);
      } else items.push({id,batch,base});
      const bytes = new TextEncoder().encode(JSON.stringify(items)).length;
      if (bytes > LIMIT) throw new Error('Queue full');
      await storeQueue(KEY, items, bytes);
      if (!same) inFlight.add(id);
      storageError=false;
      return same ? same.id : id;
    });
    if (!trackedId) return {ok:false};
    await flushAi(settings);
    if (discard.has(id)) return {ok:false};
    if (paused.has(id)) return {ok:true,paused:true};
    return {ok:true,queued:(await read()).some(item=>item.id===trackedId)};
  } catch {
    storageError=true;
    // Overload never evicts older observations. Surface a possible gap even
    // after worker restart if there is space for a small count-only marker.
    await serial(async()=>{
      const status=await health();
      await chrome.storage.local.set({[HEALTH]:{...status,writeFailedAt:Date.now()}});
    }).catch(()=>{});
    return {ok:false};
  } finally {
    inFlight.delete(id);
    paused.delete(id);
  }
}

// Serialize consent and queue changes with enqueues. A corrupt queue/health
// record or history worker failure must never block privacy opt-out or
// resurrect a revoked site or preview.
export function pruneAi(
  cfg: ExtensionSettings, resetImages = false, change?: {key: string; previous: ExtensionSettings | null},
) {
  policyRevision++;
  return serial(async () => {
    const patch: Record<string,unknown> = change ? {[change.key]:cfg} : {};
    let kept: Item[] = [];
    let queueCorrupt = false;
    try {
      const rows = await read();
      let changed = false;
      const retained: Item[] = [];
      for (const row of rows) {
        if (!row.base && change?.previous) {
          const base = target(change.previous);
          if (!isLoopbackBase(base)) {
            changed = true;
            continue;
          }
          row.base = base;
          changed = true;
        }
        if (cfg.aiImages !== true || resetImages) {
          for (const t of row.batch.turns) if (t.images !== undefined) {
            delete t.images;
            row.batch.incomplete = true;
            changed = true;
          }
        }
        if (keep(row.batch, cfg)) retained.push(row);
      }
      kept = retained;
      if (changed || rows.length !== kept.length) patch[KEY] = kept;
    } catch {
      queueCorrupt = true;
      const rawQueue = (await chrome.storage.local.get(KEY).catch(() => ({} as Record<string, unknown>)))[KEY];
      patch[QUEUE_CORRUPT] = corruptDiagnostic(rawQueue, true);
      patch[KEY] = [];
      kept = [];
    }
    if (!kept.length) {
      try {
        const status = await health();
        if (status.issue) patch[HEALTH] = {...status, issue: ''};
      } catch {
        const rawHealth = (await chrome.storage.local.get(HEALTH).catch(() => ({} as Record<string, unknown>)))[HEALTH];
        patch[HEALTH_CORRUPT] = corruptDiagnostic(rawHealth, false);
        patch[HEALTH] = {};
      }
    }
    if (Object.keys(patch).length) {
      try {
        await chrome.storage.local.set(patch);
      } catch (err) {
        if (!change) throw err;
        // Consent/opt-out persistence must still succeed even if storage is tight.
        const fallback = { ...patch };
        delete fallback[QUEUE_CORRUPT];
        delete fallback[HEALTH_CORRUPT];
        try {
          await chrome.storage.local.set(fallback);
        } catch {
          if (Array.isArray(fallback[KEY]) && fallback[KEY].length === 0) {
            await chrome.storage.local.set({ [KEY]: [] }).catch(() => {});
          }
          await chrome.storage.local.set({ [change.key]: cfg });
        }
      }
    }
    if (queueCorrupt) storageError = false;
    policyRevision++;
  });
}
