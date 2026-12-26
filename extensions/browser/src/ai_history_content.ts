import { bindBackfillReader } from './ai_backfill_content';
import { BACKFILL } from './ai_backfill';
import { discoverProjects } from './ai_history_projects';
import { discoverSources } from './ai_history_sources';
import { discoverArchived, mergeDiscovery } from './ai_history_inventory';
import { ARCHIVED, HOME, isHistoryStart, reasonOf } from './ai_history';
import { discoverHistory, historyAccount, sleep } from './ai_history_list';
import { readHistoryThread } from './ai_history_reader';
import { aiSite, privateAiView } from './ai_sites';

async function account(archive:boolean) {
  if ((!isHistoryStart(location.href) && !(archive && location.href === ARCHIVED)) || privateAiView(document)) throw Error('tab');
  for (let i = 0; i < 16; i++) {
    try { return await historyAccount(document); } catch { await sleep(300); }
  }
  throw Error('login');
}

/** Entry point only reachable through the extension messaging system. A normal
 * tab is used solely for binding explicit consent to the current workspace. */
export function bindHistoryReader() {
  if (window.top !== window) return;
  if (Object.hasOwn(BACKFILL,aiSite(location.href)??'')) return bindBackfillReader();
  if (location.origin !== new URL(HOME).origin) return;
  chrome.runtime.onMessage.addListener((msg,sender,respond) => {
    if (sender.id !== chrome.runtime.id || sender.tab || msg?.type !== 'AI_HISTORY_READ') return;
    void (async () => {
      const url = location.href;
      const scope = await account(msg.mode==='archived' && msg.extended===true);
      if (msg.mode === 'scope') return {scope};
      if (msg.scope !== scope) throw Error('account');
      const check = async (items?: unknown) => {
        if (url !== location.href || msg.url !== url || privateAiView(document)) throw Error('changed');
        if (scope !== await historyAccount(document)) throw Error('account');
        const reply = await chrome.runtime.sendMessage({type:'AI_HISTORY_CHECK',lease:msg.lease,items});
        if (!reply?.ok) throw Error(reply?.error || 'cancelled');
        return true;
      };
      await check();
      if (msg.mode === 'list' && url === HOME) {
        const progress = async (items:import('./ai_history').Listing[])=>{ await check(items); };
        const visible = await discoverHistory(document,check,progress).catch(e=>{
          if (!msg.extended || !['empty','list'].includes(reasonOf(e))) throw e;
          return {items:[],exhausted:false,reason:'partial'};
        });
        await check();
        if (msg.extended !== true) return {result:visible};
        const extra = await discoverSources(document,check,progress);
        const projects = await discoverProjects(document,check,progress);
        await check();
        return {result:mergeDiscovery(visible,extra,projects)};
      }
      if (msg.mode==='archived' && msg.extended===true && url===ARCHIVED) {
        const result = await discoverArchived(document,check,async rows=>{await check(rows);});
        await check();
        return {result};
      }
      if (msg.mode === 'read') {
        const result = await readHistoryThread(document,url,check,msg.images === true,msg.blockedDomains);
        await check();
        return {result};
      }
      throw Error('invalid');
    })().then(data => respond({ok:true,...data}), e => respond({ok:false,error:reasonOf(e)}));
    return true;
  });
}
