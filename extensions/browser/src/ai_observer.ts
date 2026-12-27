import { aiSession, aiSite, readAiPage, type AiPage, type AiTurn } from './ai_sites';
import { stableShortHash } from './sanitizer';
import { parseSettings } from './types';
import { siteEnabled } from './ai_routes';
export { siteEnabled } from './ai_routes';

export interface SentTurn extends Omit<AiTurn, 'pending'> {index: number; occurrence: number}
export interface AiBatch extends Omit<AiPage, 'turns'> {
  host: string;
  observed_at: number;
  turns: SentTurn[];
}

type Candidate = { value: string; since: number; sent: boolean };
const STABLE_MS = 1600;
const RETRY_MS = 5000;
const RECEIPT_MS = 90000;
const MAX_PAUSED = 8000;

function sameThread(previous: string, current: string) {
  const session = aiSession(current);
  return session && aiSite(previous) === aiSite(current) && session === aiSession(previous);
}

/** Never send an unfinished reply as a completed turn. Track each role
 * independently, so a long-running answer doesn't mask the user's question. */
export class StableTurns {
  private route = '';
  private last = '';
  private lastRoute = '';
  // Some sites replace a transcript one row at a time. A changed page
  // signature alone cannot establish ownership of its remaining rows.
  private owners = new Map<string, string>();
  private reservations = new WeakMap<AiBatch, {stamp: string; version: Candidate}[]>();
  needsSettlement = false;
  private turns = new Map<string, Candidate>();

  // Shared only within this document. Retain bounded opaque fingerprints
  // across reconfiguration, BFCache restoration and SPA navigation.
  constructor(private readonly paused = new Set<string>()) {}

  private discardUnsettled(visible?: Set<string>) {
    for (const [key, turn] of this.turns) {
      if (!turn.sent && !visible?.has(key)) this.turns.delete(key);
    }
  }

  /** Do not release a newer version or forget a sibling batch that the worker
   * already accepted. A pause is an intentional discard, not a retry. */
  settle(batch: AiBatch, outcome: 'ok' | 'paused' | 'retry', now: number) {
    const claims = this.reservations.get(batch);
    if (!claims) return;
    this.reservations.delete(batch);
    for (const {stamp, version} of claims) {
      if (outcome === 'paused') {
        this.paused.add(stamp);
        if (this.paused.size > MAX_PAUSED) this.paused.delete(this.paused.values().next().value!);
      }
      if (outcome === 'retry') {
        version.sent = false;
        version.since = now;
      }
    }
  }

  observe(page: AiPage | null, url: string, now: number): AiBatch[] {
    this.needsSettlement = false;
    const provider = aiSite(url);
    const session = aiSession(url);
    const route = provider + '/' + session;
    if (route !== this.route) {
      this.route = route;
      this.turns.clear();
    }
    if (!page || !session || page.provider !== provider || page.session !== session) {
      this.discardUnsettled();
      return [];
    }
    // SPA routing can publish the next URL long before it swaps the DOM.
    const keys = page.turns.flatMap(t => {
      if (t.rendered_key) return [provider + ':row:' + t.rendered_key];
      if (t.pair) return [provider + ':pair:' + t.pair];
      if (!t.id) return [];
      // Short ordinals may be reused across sessions by some renderers.
      const local = /^\d{1,9}$/.test(t.id) ? ':' + stableShortHash(t.text) : '';
      return [provider + ':id:' + t.id + local];
    });
    if (keys.some(k => this.owners.has(k) && this.owners.get(k) !== session)) {
      this.discardUnsettled();
      return [];
    }
    for (const k of keys) {
      this.owners.set(k, session);
      if (this.owners.size > 8000) this.owners.delete(this.owners.keys().next().value!);
    }
    const signature = stableShortHash(JSON.stringify(page.turns.map(t =>
      [t.role, t.id, t.pair, t.rendered_index, t.rendered_key, t.text])));
    if (this.lastRoute !== route && this.last === signature) return [];
    this.last = signature;
    this.lastRoute = route;
    const counts = new Map<string, number>();
    const visible = new Set<string>();
    const results: AiBatch[] = [];
    let size = 0, media = 0;
    const title = page.title.slice(0, 300);
    for (const [offset, turn] of page.turns.entries()) {
      const index = turn.rendered_index ?? offset;
      const hash = stableShortHash(turn.role + '\n' + turn.text);
      const occurrence = counts.get(hash) ?? 0;
      counts.set(hash, occurrence + 1);
      const key = turn.id ? 'native-' + turn.id : turn.pair ? turn.pair + ':' + turn.role
        : turn.rendered_key ? 'page:' + turn.rendered_key + ':' + turn.role
        : hash + ':' + (turn.rendered_index ?? occurrence);
      if (turn.pending || !turn.text.trim()) {
        this.turns.delete(key);
        continue;
      }
      const stamp = stableShortHash(JSON.stringify([provider, session, key, hash]));
      if (this.paused.has(stamp)) continue;
      visible.add(key);
      const value = stableShortHash(JSON.stringify([turn, index, title, page.incomplete]));
      const old = this.turns.get(key);
      if (old?.value !== value) {
        this.needsSettlement = true;
        this.turns.set(key, {value, since: now, sent: false});
        continue;
      }
      if (old.sent) continue;
      if (now - old.since < STABLE_MS) {
        this.needsSettlement = true;
        continue;
      }
      const {pending: _, ...clean} = turn;
      let batch = results.at(-1);
      const bytes = turn.images?.reduce((n, i) => n + i.png.length, 0) ?? 0;
      if (!batch || batch.turns.length >= 24 || size + turn.text.length > 220000 || media + bytes > 512 * 1024) {
        batch = { provider, session, title, turns: [], host: new URL(url).hostname,
          observed_at: now, incomplete: page.incomplete };
        results.push(batch);
        size = media = 0;
      }
      batch.turns.push({ ...clean, index, occurrence });
      if (!this.reservations.has(batch)) this.reservations.set(batch, []);
      this.reservations.get(batch)!.push({stamp, version:old});
      media += bytes;
      size += turn.text.length;
      old.sent = true;
    }
    // A disappearing draft cannot borrow time from its previous mount.
    this.discardUnsettled(visible);
    return results;
  }
}

/** Site-specific path replaces ordinary page reading, including on shared,
 * temporary and login routes. Mutation callbacks do not read typing fields. */
export function monitorAiPage() {
  let gate = false;
  let images = false;
  let blocked: string[] = [];
  const paused = new Set<string>();
  let stable = new StableTurns(paused);
  let timer: number | undefined;
  let routeTimer: number | undefined;
  let due = 0;
  let lastUrl = '';
  let generation = 0;
  let delivery = 0;
  let waitingForClass = true;
  let state = 'disabled';
  let count = 0;
  let lastCheck = Date.now();
  const stopRouteTimer = () => {
    if (routeTimer !== undefined) {
      window.clearInterval(routeTimer);
      routeTimer = undefined;
    }
  };
  const syncRouteTimer = () => {
    if (!gate || document.hidden) {
      stopRouteTimer();
      return;
    }
    if (routeTimer !== undefined) return;
    routeTimer = window.setInterval(() => {
      if (!gate || document.hidden) {
        stopRouteTimer();
        return;
      }
      if (location.href !== lastUrl) {
        if (!sameThread(lastUrl, location.href)) {
          count = 0;
          state = 'waiting';
        }
        schedule(0);
      } else if (Date.now() - lastCheck >= 30000) {
        lastCheck = Date.now();
        schedule(0);
      }
    }, 900);
  };
  const schedule = (delay: number) => {
    if (!gate) return;
    const at = Date.now() + delay;
    if (timer !== undefined && due <= at) return;
    window.clearTimeout(timer);
    due = at;
    timer = window.setTimeout(scan, delay);
  };
  async function scan() {
    timer = undefined;
    if (!gate) return;
    const url = location.href;
    lastUrl = url;
    const gen = generation;
    let page: AiPage | null;
    try {
      page = readAiPage(document, url, 'live', images, blocked);
    } catch {
      delivery++;
      stable.observe(null, url, Date.now());
      state = 'error';
      count = 0;
      schedule(RETRY_MS);
      return;
    }
    if (url !== location.href || gen !== generation || !gate) return;
    waitingForClass = !page || page.turns.some(t => t.pending);
    const snapshot = stable;
    const batches = snapshot.observe(page, url, Date.now());
    count = page?.turns.length ?? 0;
    if (!page) {
      delivery++;
      state = aiSession(url) ? 'waiting' : 'excluded';
    } else if (!batches.length && state !== 'saved' && state !== 'queued' && state !== 'paused') state = 'waiting';
    if (stable.needsSettlement) schedule(STABLE_MS + 100);
    if (!batches.length) return;
    state = 'waiting';
    // Submit the entire settled snapshot before awaiting the worker. A slow
    // Hub probe for the first 24 turns must not strand later batches in a tab.
    const round = ++delivery;
    const results = await Promise.all(batches.map(async batch => {
      let result;
      let timeout: number | undefined;
      try {
        result = await Promise.race([
          chrome.runtime.sendMessage({type:'SAVE_AI_TURNS', batch}),
          new Promise<null>(resolve => { timeout = window.setTimeout(() => resolve(null), RECEIPT_MS); }),
        ]);
      } catch { /* The worker may have stopped before acknowledging the batch. */ }
      finally { window.clearTimeout(timeout); }
      const outcome = result?.ok !== true ? 'retry' : result.paused ? 'paused' : 'ok';
      // Even a late pause belongs to its original route and document.
      snapshot.settle(batch, outcome, Date.now());
      if (!gate || gen !== generation) return;
      if (outcome === 'retry') {
        schedule(RETRY_MS);
        return 'error';
      }
      return result.paused ? 'paused' : result.queued ? 'queued' : 'saved';
    }));
    if (gate && gen === generation && round === delivery && sameThread(url, location.href)) {
      state = results.includes('error') ? 'error' : results.includes('paused') ? 'paused'
        : results.includes('queued') ? 'queued' : 'saved';
    }
  }
  // Lazy images may complete without a DOM mutation.
  document.addEventListener('load', event => {
    if (images && gate && event.target instanceof HTMLImageElement) schedule(250);
  }, true);
  const observer = new MutationObserver(records => {
    // Some sites end streaming by removing only a CSS class. Ignore unrelated
    // animation churn once all visible replies have settled.
    if (!waitingForClass && records.every(r => r.attributeName === 'class')) return;
    schedule(650);
  });
  async function configure(retry = 1000) {
    const gen = ++generation;
    gate = false;
    observer.disconnect();
    window.clearTimeout(timer);
    timer = undefined;
    stopRouteTimer();
    state = 'disabled';
    count = 0;
    waitingForClass = true;
    stable = new StableTurns(paused);
    // A channel can also hang without rejecting. A late grant from a timed
    // out configuration is ignored via the same generation guard.
    timer = window.setTimeout(() => { void configure(); }, 10000);
    let cfg;
    try {
      cfg = await chrome.runtime.sendMessage({type:'GET_CONFIG'});
    } catch { /* Stay closed and retry after a transient worker failure. */ }
    if (gen !== generation) return;
    window.clearTimeout(timer);
    timer = undefined;
    const settings = cfg?.settings && parseSettings(cfg.settings);
    if (!settings) {
      state = 'error';
      timer = window.setTimeout(() => { void configure(Math.min(30000, retry * 2)); }, retry);
      return;
    }
    if (cfg.incognito || cfg.historyManaged || !siteEnabled(location.href, settings)) return;
    state = 'waiting';
    images = settings.aiImages === true;
    blocked = settings.blockedDomains;
    gate = true;
    observer.observe(document.documentElement, {
      childList: true, subtree: true, characterData: true, attributes: true,
      attributeFilter: ['data-is-streaming','data-streaming','hidden','aria-hidden','aria-busy','data-message-status','data-status',
        'class','aria-label','aria-pressed','data-testid','data-message-role','data-message-author-role','data-role',
        'data-msg-id','message-id','data-private','data-sensitive','contenteditable',
        'data-created-at','data-create-time','data-timestamp','datetime',
        'data-message-id','data-message-uuid','data-temporary-chat','data-incognito','data-share-view',
        'data-session-id','data-session-switch-state','data-transcript-hidden','data-surface-pane-active',
        'data-archer-id','data-conversation-turn-id','data-chat-list-key','data-chat','data-chat-question-wrap',
        'data-chat-answers-wrap','data-conv-id','data-conv-speaker','data-conv-idx','data-conv-sensitive',
        'data-accepted-prompt-id','data-user-message-bubble','data-chatgpt-assistant-response',
        'data-final-response','data-response-body','data-talvt-turn-state','src','srcset'],
    });
    syncRouteTimer();
    schedule(150);
  }
  chrome.storage.onChanged.addListener((changes, area) => {
    if (area === 'local' && changes.context_hub_settings_v1) void configure();
  });
  chrome.runtime.onMessage?.addListener(msg => {
    if (msg?.type === 'BROWSER_SETTINGS_CHANGED') void configure();
  });
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      stopRouteTimer();
      return;
    }
    if (!gate) return;
    lastCheck = Date.now();
    syncRouteTimer();
    if (location.href !== lastUrl && !sameThread(lastUrl, location.href)) {
      count = 0;
      state = 'waiting';
    }
    schedule(0);
  });
  window.addEventListener('pagehide', () => {
    generation++;
    gate = false;
    observer.disconnect();
    window.clearTimeout(timer);
    timer = undefined;
    stopRouteTimer();
  });
  window.addEventListener('pageshow', event => { if (!gate || event.persisted) void configure(); });
  void configure();
  return () => ({state, count});
}
