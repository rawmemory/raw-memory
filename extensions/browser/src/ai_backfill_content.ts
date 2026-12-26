import { backfillSite, type OtherSite } from './ai_backfill';
import { bindSidebar, discoverSidebar } from './ai_backfill_list';
import { readBackfillThread } from './ai_backfill_reader';
import { reasonOf, type Listing } from './ai_history';
import { sleep } from './ai_history_list';
import { privateAiView } from './ai_sites';

type Request={site:OtherSite;mode:string;url:string;lease:string;anchor?:string;scope?:string;
  images?:boolean;blockedDomains?:string[]};

async function read(msg:Request) {
  const {url,site}=msg;
  function live() {
    if (location.href!==url || backfillSite(url)!==site || privateAiView(document)) throw Error('changed');
  }
  const check=async (items?:Listing[])=>{
    live();
    const ack=await chrome.runtime.sendMessage({type:'AI_HISTORY_CHECK',site,lease:msg.lease,items});
    if (!ack?.ok) throw Error(ack?.error||'cancelled');
    live();
    return true;
  };
  const managed=msg.mode!=='scope';
  if (managed && (!msg.scope || !msg.anchor || !msg.lease)) throw Error('invalid');
  for (let i=0;;i++) {
    live();
    if (managed && i%5===0) await check();
    let bound;
    try {bound=await bindSidebar(document,site,msg.anchor,msg.scope);}
    catch(e) {
      if (i>=30) throw e;
      await sleep(400);
      continue;
    }
    live();
    if (!managed) return {scope:bound.scope,anchor:bound.anchor};
    const guard=async(items?:Listing[])=>{
      bound.check();
      await check(items);
      bound.check();
      return true;
    };
    let result;
    if (msg.mode==='list') result=await discoverSidebar(document,site,guard,async items=>{await guard(items);});
    else if (msg.mode==='read') result=await readBackfillThread(document,url,guard,msg.images===true,msg.blockedDomains);
    else throw Error('invalid');
    await guard();
    return {result};
  }
}
export function bindBackfillReader() {
  chrome.runtime.onMessage.addListener((msg,sender,respond)=>{
    if (sender.id!==chrome.runtime.id || sender.tab || msg?.type!=='AI_HISTORY_READ' ||
        !msg.site || msg.site!==backfillSite(location.href)) return;
    void read(msg).then(r=>respond({ok:true,...r}),e=>respond({ok:false,error:reasonOf(e)}));
    return true;
  });
}
