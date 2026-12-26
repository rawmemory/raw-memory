import { type HistorySite } from './ai_backfill';
import type { AiPage } from './ai_sites';
import { AI_HOSTS, HISTORY_MAX_TURNS } from './ai_routes';
import type { AiBatch } from './ai_observer';
import type { Discovery } from './ai_history_list';
import { digest, plan, reasonOf, sessionKey, statusOf, validJob, validScan,
  type Entry, type HistoryAction, type HistoryJob, type Listing } from './ai_history';

type HistoryBatch = AiBatch & {history:true};
export interface HistoryIO {
  readonly site?: HistorySite;
  load(): Promise<unknown>;
  store(job?: HistoryJob): Promise<void>;
  scope(tabId: number, anchor?:string): Promise<string|{anchor:string;scope:string}>;
  // Checks the current site switch, block list, local approval, privacy pause
  // and destination binding. No reads of previous chats from the workbench.
  authorize(base?: string): Promise<string>;
  list(scope:string, progress:(items:Listing[])=>Promise<void>, active:()=>boolean, extended?:boolean, anchor?:string): Promise<Discovery>;
  read(scope:string, path:string, active:()=>boolean,anchor?:string): Promise<AiPage>;
  send(base:string, data:HistoryBatch): Promise<number>;
  cancel(): Promise<void>;
}

export function historyBatches(page: AiPage, now: number,site:HistorySite='chatgpt'): HistoryBatch[] {
  const batches: HistoryBatch[] = [];
  const repeats = new Map<string,number>();
  let length = 0, media = 0;
  let last = -1;
  const ordered = page.turns.some(t => t.history_index !== undefined);
  for (const [index, turn] of page.turns.entries()) {
    const {pending, history_index, ...clean} = turn;
    if (ordered) {
      if (site !== 'doubao' || !turn.id || turn.rendered_index !== undefined ||
          history_index === undefined || !Number.isSafeInteger(history_index) ||
          history_index <= last || history_index >= HISTORY_MAX_TURNS) throw Error('unreadable');
      last = history_index;
    }
    if (pending || !turn.text?.trim() || turn.text.length > 60000 ||
        (turn.role !== 'assistant' && turn.role !== 'user')) throw Error('unreadable');
    const signature = turn.role + '\n' + turn.text;
    const occurrence = repeats.get(signature) ?? 0;
    repeats.set(signature, occurrence + 1);
    let batch = batches.at(-1);
    const bytes = turn.images?.reduce((n, i) => n + i.png.length, 0) ?? 0;
    if (!batch || batch.turns.length === 24 || length + turn.text.length > 220000 || media + bytes > 512 * 1024) {
      batch = {provider: site, session: page.session, title: page.title, host:AI_HOSTS[site][0],
        history:true, incomplete:page.incomplete, observed_at:now, turns:[]};
      batches.push(batch);
      length = media = 0;
    }
    media += bytes;
    length += turn.text.length;
    batch.turns.push({...clean, index:history_index ?? turn.rendered_index ?? index, occurrence});
  }
  return batches;
}

const running = (j?:HistoryJob) => j?.phase === 'reading' || j?.phase === 'discovering';
const day = 86_400_000;
const missingSources = (j:HistoryJob)=> !!j.extended && (!j.sources ||
  Object.values(j.sources).some(x=>x==='partial'||x==='unavailable'));

/** One writer per extension installation. Checkpoints describe only acknowledged
 * sessions. After termination the in-flight thread is replayed idempotently. */
export class HistorySync {
  private job?: HistoryJob;
  private get site() {return this.io.site ?? 'chatgpt';}
  private initialized = false;
  private chain: Promise<void> = Promise.resolve();
  private generation = 0;
  private work?: Promise<void>;

  constructor(private io:HistoryIO) {}

  private serial<T>(fn:()=>Promise<T>): Promise<T> {
    const next = this.chain.then(fn, fn);
    this.chain = next.then(()=>{},()=>{});
    return next;
  }

  private async init() {
    if (this.initialized) return;
    const data = await this.io.load();
    if (data !== undefined && !validJob(data,this.site)) throw Error('storage');
    this.job = data;
    this.initialized = true;
  }

  private async persist(job:HistoryJob) {
    job.updatedAt = Date.now();
    try { await this.io.store(structuredClone(job)); }
    catch {
      this.generation++;
      job.phase = 'blocked';
      job.reason = 'storage';
      throw Error('storage');
    }
  }

  async control(action: HistoryAction, tabId?: number, automatic = false, extended = false) {
    try {
      return await this.serial(async () => {
        if (action === 'stop') {
          this.generation++;
          await this.io.cancel();
          await this.io.store();
          this.job = undefined;
          this.initialized = true;
          return {ok:true,status:statusOf()};
        }
        await this.init();
        let j = this.job;
        if (action === 'status') return {ok:true,status:statusOf(j)};
        if (action === 'pause') {
          if (!j) throw Error('disabled');
          this.generation++;
          j.phase='paused';
          j.reason='';
          await this.io.cancel();
          await this.persist(j);
          return {ok:true,status:statusOf(j)};
        }
        if (this.work && running(j)) throw Error('busy');
        if (!Number.isInteger(tabId)) throw Error('tab');
        if (action !== 'start' && !j) throw Error('disabled');
        if (extended && this.site!=='chatgpt') throw Error('invalid');
        const binding = j?.anchor && action!=='start' ? await this.io.scope(tabId!,j.anchor) : await this.io.scope(tabId!);
        const scope = typeof binding==='string' ? binding : binding.scope;
        if (action !== 'start' && j?.scope !== scope) throw Error('account');
        const base = await this.io.authorize(action === 'start' ? undefined : j?.base);
        if (action === 'start') {
          j = {version:1,scope,base,...(typeof binding==='string'?{}:{site:this.site,anchor:binding.anchor}),automatic,extended,phase:'discovering',updatedAt:Date.now(),reason:'',
            scanned:false,listing:true,entries:[]};
          if (!validJob(j,this.site)) throw Error('invalid');
          this.job = j;
        }
        if (!j) throw Error('disabled');
        if (action === 'refresh' || action === 'rescan') {
          j.listing = true;
          j.force = action === 'rescan';
        }
        if (action === 'retry') {
          for (const e of j.entries) if (e.error || e.partial) {
            e.pending=true;
            delete e.hash;
          }
          j.listing = !j.scanned || missingSources(j);
        }
        await this.launch(j);
        return {ok:true,status:statusOf(j)};
      });
    } catch (e) { return {ok:false,error:reasonOf(e,'storage'),status:statusOf(this.job)}; }
  }

  async wake() {
    await this.serial(async () => {
      await this.init();
      const j = this.job;
      if (!j || this.work || j.phase === 'paused') return;
      const age = Date.now()-j.updatedAt;
      if (j.phase === 'done' && j.automatic && age >= day) j.listing = true;
      else if (!running(j) && !(j.phase === 'blocked' && j.reason==='offline'
        && age >= 300_000)) return;
      await this.launch(j);
    });
  }

  async settingsChanged() {
    return this.serial(async () => {
      try {
        await this.init();
      } catch (e) {
        // Even with a corrupt checkpoint, still cancel any in-flight work or tab lease.
        this.generation++;
        await this.io.cancel().catch(() => {});
        throw e;
      }
      if (!this.job) return;
      this.generation++;
      this.job.phase = 'paused';
      this.job.reason = 'disabled';
      await this.io.cancel();
      await this.persist(this.job);
    });
  }

  private async launch(j:HistoryJob) {
    const gen = ++this.generation;
    await this.io.cancel();
    j.phase = j.listing ? 'discovering' : 'reading';
    if (j.listing) {
      j.scanned = false;
      delete j.sources;
    }
    j.reason = '';
    await this.persist(j);
    const active = () => this.generation === gen && running(j);
    const update = (change:()=>void) => this.serial(async () => {
      if (!active()) throw Error('cancelled');
      change();
      await this.persist(j);
    });
    const task = this.run(j,active,update).catch(async e => {
      if (active()) await update(()=>{ j.phase='blocked'; j.reason=reasonOf(e); });
    }).catch(()=>{}).finally(() => { if (task === this.work) this.work = undefined; });
    this.work = task;
  }

  async idle() { await this.work; }

  private async run(j:HistoryJob, active:()=>boolean, update:(change:()=>void)=>Promise<void>) {
    await this.io.authorize(j.base);
    if (!active()) return;
    if (j.listing) {
      const initial = j.entries;
      const discovered:Listing[] = [];
      const r = await this.io.list(j.scope, async items => {
        discovered.push(...items);
        await update(()=>{ j.entries = plan(discovered, initial, false,false,this.site); });
      },active,!!j.extended,j.anchor);
      if (j.extended && !validScan(r.sources)) throw Error('stale');
      if (!r.items.length) throw Error(r.reason || 'empty');
      await update(()=>{
        j.entries = plan(r.items, initial, r.exhausted && !r.reason, j.force,this.site);
        if (j.extended && r.sources) j.sources = r.sources;
        delete j.force;
        j.scanned = r.exhausted;
        j.listing = false;
        j.reason = r.reason;
        j.phase = 'reading';
      });
    }
    for (const entry of j.entries) {
      if (!active()) return;
      if (!entry.pending) continue;
      try {
        await this.io.authorize(j.base);
        if (!active()) return;
        const page = j.anchor ? await this.io.read(j.scope,entry.path,active,j.anchor)
          : await this.io.read(j.scope,entry.path,active);
        if (!active()) return;
        const receipt = await this.transfer(page,entry,j.base,active);
        await update(()=>{
          Object.assign(entry, receipt, {pending:false, checkedAt:Date.now(), skipped:false});
          delete entry.error;
        });
      } catch (e) {
        const reason = reasonOf(e);
        if (!['unreadable','timeout','invalid','limit'].includes(reason)) throw e;
        await update(()=>{ entry.pending=false; entry.error=reason; });
      }
    }
    await update(()=>{
      j.phase='done';
      if (!j.reason && (!j.scanned || missingSources(j) || j.entries.some(e=>e.partial || e.error))) j.reason='partial';
    });
  }

  private async transfer(page:AiPage, entry:Entry, base:string, active:()=>boolean) {
    if (!page || page.provider !== this.site || page.session !== sessionKey(entry.path)
      || !Array.isArray(page.turns) || !page.turns.length) throw Error('unreadable');
    const hash = await digest(JSON.stringify(page));
    let partial = page.incomplete;
    if (hash !== entry.hash || entry.partial || entry.error) {
      const packets = historyBatches(page,Date.now(),this.site);
      let stored = 0;
      for (const batch of packets) {
        if (!active()) throw Error('cancelled');
        await this.io.authorize(base);
        if (!active()) throw Error('cancelled');
        const filtered = await this.io.send(base,batch);
        if (!Number.isSafeInteger(filtered) || filtered < 0 || filtered > batch.turns.length) throw Error('invalid');
        if (filtered) partial=true;
        stored += batch.turns.length-filtered;
      }
      if (!stored) throw Error('unreadable');
      // The write-only receiver doesn't disclose which rows were filtered.
      return {hash,count:stored,undated:Math.min(stored,page.turns.filter(t=>!t.at).length),partial};
    }
    return {hash,count:entry.count,undated:entry.undated,partial};
  }
}
