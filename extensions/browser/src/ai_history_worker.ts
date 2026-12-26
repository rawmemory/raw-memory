import { validReceipt } from './ai_receipt';
import { backfillSite, backfillPath, siteHome, type HistorySite } from './ai_backfill';
import { mergeArchive } from './ai_history_inventory';
import { ARCHIVED, ACTIONS, HISTORY_ALARM, HISTORY_KEY, HOME, LIMIT, isHistoryStart, reasonOf, validJob, validListing,
  type HistoryAction, type Listing, type HistoryJob } from './ai_history';
import { HistorySync, type HistoryIO } from './ai_history_sync';
import { siteEnabled } from './ai_routes';
import { storeQueue } from './queue_storage';
import { LOCAL_HUB, isLocalHubUrl, type ExtensionSettings } from './types';
import type { AiPage } from './ai_sites';
import type { Discovery } from './ai_history_list';

const MANAGED = 'raw_ai_history_tab_v1';
const wait = (ms: number) => new Promise<void>(r=>setTimeout(r,ms));
type Lease = {id:number; url:string; key:string};
type Active = Lease & {base:string; checkedAt:number; current:()=>boolean; progress?:(list:Listing[])=>Promise<void>};
type Settings = () => Promise<ExtensionSettings>;

export function needsHistoryAlarm(j?: HistoryJob): boolean {
  if (!j) return false;
  if (j.phase === 'discovering' || j.phase === 'reading') return true;
  if (j.phase === 'done' && j.automatic) return true;
  if (j.phase === 'blocked' && j.reason === 'offline') return true;
  return false;
}

function baseFor(cfg:ExtensionSettings, site:HistorySite) {
  const base = cfg.hubUrl.trim().replace(/\/$/, '');
  if (!siteEnabled(siteHome(site),cfg) || !LOCAL_HUB.test(base) || !isLocalHubUrl(base)) throw Error('disabled');
  return base;
}

async function post(base:string, body?:object) {
  try {
    const response = await fetch(base+'/api/v2/ai-chat/capture',{
      method:'POST',credentials:'omit',redirect:'error',signal:AbortSignal.timeout(15_000),
      ...(body ? {headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}
        : {headers:{'X-RM-AI':'check'}}),
    });
    if (response.status === 423) throw Error('privacy');
    if (response.status === 403) throw Error('approval');
    if (!response.ok) throw Error(body && response.status<500 ? 'invalid' : 'offline');
    return await response.json();
  } catch (e) { throw Error(reasonOf(e,'offline')); }
}

export class HistoryWorker implements HistoryIO {
  readonly sync = new HistorySync(this);
  private lease?: Active;
  private readonly ownedTabs = new Set<number>();
  constructor(private settings:Settings,readonly site:HistorySite='chatgpt') {}
  private key(name:string){return this.site==='chatgpt'?name:name+'_'+this.site;}
  private allows(url:string){return this.site==='chatgpt'?isHistoryStart(url):backfillSite(url)===this.site;}
  private payload(){return this.site==='chatgpt'?{}:{site:this.site};}
  get alarm(){return this.key(HISTORY_ALARM);}

  private async reconcileAlarm(j?: HistoryJob) {
    if (needsHistoryAlarm(j)) {
      if (!(await chrome.alarms?.get?.(this.alarm))) {
        await chrome.alarms?.create?.(this.alarm, { periodInMinutes: 1 });
      }
    } else {
      await chrome.alarms?.clear?.(this.alarm);
    }
  }

  async load() {
    return (await chrome.storage.local.get(this.key(HISTORY_KEY)))[this.key(HISTORY_KEY)];
  }
  async store(j?:HistoryJob) {
    if (j) {
      const bytes = new TextEncoder().encode(JSON.stringify(j)).length;
      try {
        await storeQueue(this.key(HISTORY_KEY), j, bytes);
      } catch (e) {
        await chrome.alarms?.clear?.(this.alarm).catch(() => {});
        throw e;
      }
      await this.reconcileAlarm(j);
    } else {
      await chrome.storage.local.remove(this.key(HISTORY_KEY));
      await chrome.alarms?.clear?.(this.alarm);
    }
  }
  async authorize(previous?:string) {
    const base = baseFor(await this.settings(),this.site);
    if (previous && base !== previous) throw Error('disabled');
    if ((await post(base))?.ready !== true) throw Error('approval');
    return base;
  }
  async send(base:string,batch:Parameters<HistoryIO['send']>[1]) {
    const cfg = await this.settings();
    if (baseFor(cfg,this.site) !== base || (cfg.aiImages !== true && batch.turns.some(t => t.images !== undefined))) throw Error('disabled');
    const result = await post(base,batch);
    if (!validReceipt(result,batch.turns.length)) throw Error('invalid');
    return result.filtered;
  }
  async scope(tabId:number,anchor?:string) {
    const tab = await chrome.tabs.get(tabId).catch(()=>null);
    if (!tab?.url || !tab.active || tab.incognito || !this.allows(tab.url)) throw Error('tab');
    const response = await chrome.tabs.sendMessage(tabId,{type:'AI_HISTORY_READ',mode:'scope',...this.payload(),...(this.site==='chatgpt'?{}:{url:tab.url,anchor})}, {frameId:0})
      .catch(()=>null);
    if (!response?.ok || !response.scope) throw Error(response?.error || 'stale');
    if (this.site==='chatgpt') return response.scope as string;
    if (!backfillPath(this.site,response.anchor) || (anchor && anchor!==response.anchor)) throw Error('account');
    return {scope:response.scope as string,anchor:response.anchor as string};
  }

  static async managedBy(workers:HistoryWorker[],id?:number) {
    if (id===undefined) return false;
    if (workers.some(w=>w.lease?.id===id)) return true;
    if (!chrome.storage.session) return false;
    const keys=workers.map(w=>w.key(MANAGED));
    const leases=await chrome.storage.session.get(keys);
    return keys.some(k=>leases[k]?.id===id);
  }
  async managed(id?:number) {
    if (id === undefined) return false;
    if (this.lease?.id === id) return true;
    if (!chrome.storage.session) return false;
    return (await chrome.storage.session.get(this.key(MANAGED)))[this.key(MANAGED)]?.id === id;
  }

  // Session storage can survive an MV3 worker restart, unlike tab IDs across a
  // browser restart. Do not navigate or close a user tab on a stale local ID.
  async cancel() {
    const held: Lease | undefined = this.lease ?? (await chrome.storage.session?.get(this.key(MANAGED)))?.[this.key(MANAGED)];
    this.lease = undefined;
    if (held) await this.release(held);
  }
  private async release(held:Lease) {
    const owned = this.ownedTabs.delete(held.id);
    if (this.lease?.key === held.key) this.lease = undefined;
    const tab = await chrome.tabs.get(held.id).catch(()=>null);
    const destination = tab?.pendingUrl || tab?.url;
    if (tab && !tab.active && !tab.incognito && (owned || destination === held.url || destination === 'about:blank')) {
      await chrome.tabs.remove(held.id).catch(()=>{});
    }
    const old = (await chrome.storage.session?.get(this.key(MANAGED)))?.[this.key(MANAGED)];
    if (old?.key === held.key) await chrome.storage.session?.remove(this.key(MANAGED));
  }

  private async verify(held:Active) {
    if (this.lease !== held || !held.current()) throw Error('cancelled');
    const tab = await chrome.tabs.get(held.id).catch(()=>null);
    if (!tab || tab.incognito || tab.active) {
      this.ownedTabs.delete(held.id);
      throw Error('interrupted');
    }
    const url = tab.pendingUrl || tab.url;
    if (url !== held.url && url !== 'about:blank') {
      if (url && /^https:\/\/(?:auth\.openai\.com\/|chatgpt\.com\/(?:auth|login))/.test(url)) throw Error('login');
      throw Error('changed');
    }
    return tab;
  }

  async heartbeat(msg:{lease?:string;items?:Listing[]},sender:chrome.runtime.MessageSender) {
    const held = this.lease;
    if (!held || sender.id !== chrome.runtime.id || sender.frameId !== 0 || sender.tab?.incognito ||
        sender.tab?.id !== held.id || sender.url !== held.url || msg.lease !== held.key ||
        (sender.documentLifecycle && sender.documentLifecycle !== 'active')) return {ok:false,error:'cancelled'};
    try {
      await this.verify(held);
      if (baseFor(await this.settings(),this.site) !== held.base) throw Error('disabled');
      if (msg.items || Date.now() - held.checkedAt >= 4000) {
        await this.authorize(held.base);
        await this.verify(held);
        held.checkedAt = Date.now();
      }
      if (msg.items) {
        if (!held.progress || !Array.isArray(msg.items) || msg.items.length>LIMIT || !msg.items.every(e=>validListing(e,this.site))) {
          throw Error('invalid');
        }
        await held.progress(msg.items);
      }
      return {ok:true};
    } catch(e) { return {ok:false,error:reasonOf(e,'cancelled')}; }
  }

  private async visit(scope:string,url:string,current:()=>boolean,progress?:(list:Listing[])=>Promise<void>,extended=false,anchor?:string) {
    const archive = this.site==='chatgpt' && !!progress && extended && url === ARCHIVED;
    if (!current() || (!archive && !this.allows(url))) throw Error('cancelled');
    const base = baseFor(await this.settings(),this.site);
    const tab = await chrome.tabs.create({active:false,url:'about:blank'}).catch(()=>null);
    if (tab?.id === undefined || tab.incognito || tab.active) {
      if (tab?.id !== undefined) await chrome.tabs.remove(tab.id).catch(()=>{});
      throw Error('tab');
    }
    this.ownedTabs.add(tab.id);
    const held:Active = {id:tab.id,url,key:crypto.randomUUID(),base,checkedAt:0,current,progress};
    if (!current()) { await this.release(held); throw Error('cancelled'); }
    this.lease = held;
    try {
      await chrome.storage.session.set({[this.key(MANAGED)]:{id:held.id,url,key:held.key}});
      await this.verify(held);
      await chrome.tabs.update(held.id,{url});
      const deadline = Date.now()+45_000;
      while (Date.now()<deadline) {
        const actual = await this.verify(held);
        if (actual.url === url && !actual.pendingUrl && actual.status === 'complete') {
          const policy = await this.settings();
          const result = await chrome.tabs.sendMessage(held.id,{type:'AI_HISTORY_READ',...this.payload(),anchor,mode:archive?'archived':progress?'list':'read',extended,
            images:!progress && policy.aiImages === true,blockedDomains:policy.blockedDomains,lease:held.key,scope,url},{frameId:0}).catch(()=>null);
          if (result) {
            await this.verify(held);
            if (!result.ok) throw Error(result.error || 'unreadable');
            // A final page may have produced too few items to emit progress.
            await this.authorize(held.base);
            await this.verify(held);
            return result.result;
          }
        }
        await wait(500);
      }
      throw Error('timeout');
    } finally {
      await this.release(held);
    }
  }
  async list(scope:string,progress:(items:Listing[])=>Promise<void>,current:()=>boolean,extended=false,anchor?:string):Promise<Discovery> {
    if (this.site!=='chatgpt') {
      if (extended || !anchor || !backfillPath(this.site,anchor)) throw Error('invalid');
      // Kimi can show only fifteen recent links in its compact sidebar.
      const start=this.site==='kimi'?'/chat/history':anchor;
      const list:Discovery=await this.visit(scope,new URL(start,siteHome(this.site)).href,current,progress,false,anchor);
      if (!list || !Array.isArray(list.items) || list.items.length>LIMIT ||
          !list.items.every(e=>validListing(e,this.site)) || typeof list.exhausted!=='boolean' ||
          !['','limit','timeout','partial'].includes(list.reason)) throw Error('list');
      return list;
    }
    const result:Discovery = await this.visit(scope,HOME,current,progress,extended);
    if (!extended) return result;
    if (!result.sources) throw Error('stale');
    await this.authorize();
    const archived = await this.visit(scope,ARCHIVED,current,progress,true).catch(e=>{
      // An unavailable rendering never erases already discovered sources.
      // Consent, tab ownership and account failures always interrupt the job.
      if (!['unreadable','timeout','list','empty'].includes(reasonOf(e,'cancelled'))) throw e;
      return {items:[],state:'unavailable'};
    });
    return mergeArchive(result,archived);
  }
  async read(scope:string,path:string,current:()=>boolean,anchor?:string):Promise<AiPage> {
    if (this.site!=='chatgpt' && (!anchor || !backfillPath(this.site,path) || !backfillPath(this.site,anchor))) throw Error('invalid');
    return await this.visit(scope,new URL(path,siteHome(this.site)).href,current,undefined,false,anchor);
  }
  async control(msg:{action:HistoryAction;tabId?:number;automatic?:boolean;extended?:boolean},sender:chrome.runtime.MessageSender) {
    if (sender.id !== chrome.runtime.id || sender.tab || sender.url !== chrome.runtime.getURL('popup.html')
      || !ACTIONS.includes(msg.action)) return {ok:false,error:'invalid'};
    return this.sync.control(msg.action,msg.tabId,msg.automatic===true,msg.extended===true);
  }
  async onAlarm() {
    try {
      await this.sync.wake();
    } finally {
      const stored = await this.load().catch(() => undefined);
      if (!validJob(stored, this.site) || !needsHistoryAlarm(stored)) {
        await chrome.alarms?.clear?.(this.alarm).catch(() => {});
      }
    }
  }
  async startup() {
    const stored = await this.load();
    if (!validJob(stored, this.site) || !needsHistoryAlarm(stored)) {
      await chrome.alarms?.clear?.(this.alarm);
      return;
    }
    await this.reconcileAlarm(stored);
    await this.sync.wake();
  }
}
