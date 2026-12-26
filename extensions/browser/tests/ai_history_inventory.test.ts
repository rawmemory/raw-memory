// @vitest-environment-options {"url":"https://chatgpt.com/settings/archived-chats"}
import {describe,expect,it,vi} from 'vitest';
import {ARCHIVED,plan,validJob,statusOf,type HistoryJob,type Listing} from '../src/ai_history';
import {discoverArchived,mergeArchive,mergeDiscovery,unionLists} from '../src/ai_history_inventory';

const sample = (id:string):Listing=>({path:'/c/'+id});
const empty = {items:[],sources:{normal:'unavailable',archived:'unavailable',project:'unavailable'}} as const;
const nothing = {items:[] as Listing[],sources:empty.sources};
const success = {items:[sample('test')],exhausted:true,reason:''};
const ago = (days:number)=>Date.now()-days*86_400_000;
const ack = {path:'/c/test',pending:false,hash:'a'.repeat(64),count:2,undated:0,checkedAt:ago(.1),
  partial:false,revision:ago(15)};
const job:HistoryJob = {version:1,phase:'done',reason:'',scanned:true,scope:'b'.repeat(64),
  base:'http://localhost',automatic:false,listing:false,updatedAt:Date.now(),entries:[ack]};

describe('inventory reconciliation',()=>{
  it('counts overlapping sources once and omits untrusted fields',()=>{
    const list = mergeDiscovery(success,{items:[{...sample('test'),sources:['normal']},
      {...sample('other'),sources:['project']}],sources:{normal:'complete',project:'complete',archived:'unavailable'}},
      {items:[{path:'/g/g-example/c/test',sources:['project']}],state:'visible'});
    const r = mergeArchive(list,{items:[{path:'/c/other',sources:['archived']}],state:'visible'});
    const j = {...job,extended:true,sources:r.sources,entries:plan(r.items,[],true)};
    expect(validJob(j)).toBe(true);
    expect(r.items[0].path).toBe('/g/g-example/c/test');
    expect(statusOf(j)).toMatchObject({found:2,additional:1,counts:{sidebar:1,normal:1,archived:1,project:2},
      sources:{sidebar:'visible',normal:'complete',project:'visible',archived:'visible'}});
    expect(JSON.stringify(statusOf(j))).not.toContain('example');
    expect(validJob({...j,extended:false})).toBe(false);
    expect(validJob({...j,sources:{...j.sources,project:'synthetic'}})).toBe(false);
  });

  it('reports gaps when only the visible list worked, without crediting unavailable sources',()=>{
    const list = mergeDiscovery(success,nothing,{items:[],state:'unavailable'});
    const r=mergeArchive(list,{items:[],state:'unavailable'});
    expect(r.reason).toBe('partial');
    expect(r.sources?.archived).toBe('unavailable');
    expect(r.items).toEqual([{path:'/c/test',sources:['sidebar']}]);
  });

  it('rejects unsafe routes, metadata leakage and conflicting revisions',()=>{
    const r=unionLists([{path:'/c/a',revision:5,sources:['sidebar']}],
      [{path:'/g/g-example/c/a',revision:6,sources:['project']}],[{path:'/c/a',revision:6}]);
    expect(r).toEqual([{path:'/g/g-example/c/a',revisionConflict:true,sources:['sidebar','project']}]);
    expect(()=>unionLists([{path:'/settings/archived-chats'}])).toThrow('list');
    expect(()=>unionLists([{path:'/c/a',sources:['other' as 'normal']}])).toThrow('list');
    const dirty={path:'/c/fake',title:'not-a-checkpoint'};
    expect(unionLists([dirty])).toEqual([{path:'/c/fake'}]);
  });

  it('does not allow archive and project overlaps to erase an earlier conflict',()=>{
    const visible={...success,items:[{...sample('test'),revision:ack.revision}]};
    for(const stamp of [{revisionConflict:true as const},{revision:ack.revision+1000}]) {
      const merged=mergeDiscovery(visible,{...nothing,items:[{...sample('test'),...stamp,sources:['normal']}]},
        {items:[{...sample('test'),revision:ack.revision,sources:['project']}],state:'visible'});
      const final=mergeArchive(merged,{items:[{...sample('test'),revision:ack.revision,sources:['archived']}],state:'visible'});
      expect(final.items[0].revisionConflict).toBe(true);
      expect(plan(final.items,[ack],true)[0].pending).toBe(true);
    }
  });

  it('refreshes hot, changed, unverified and stale entries, including after a version upgrade',()=>{
    expect(plan([ack],[ack],true)[0].skipped).toBe(true);
    expect(plan([ack],[ack],true,true)[0].pending).toBe(true);
    expect(plan([{...ack,revision:ago(12)}],[ack],true)[0].pending).toBe(true);
    for(const prev of [{...ack,revision:ago(.01)},{...ack,checkedAt:ago(7.1)},
      {...ack,checkedAt:ago(2.1),undated:1},{...ack,checkedAt:undefined},{...ack,partial:true}]){
      expect(plan([prev],[prev],true)[0].pending).toBe(true);
    }
  });
});

describe('archived list rendered fallback',()=>{
  const view = (html:string,url=ARCHIVED)=>{
    history.replaceState({},'',url);
    document.body.innerHTML='<main><input><section>'+html+'</section></main>';
    return document;
  };
  const active=async()=>true;
  const skip=async()=>{};
  it('extracts eligible IDs without clicking archive controls or reading forms or titles',async()=>{
    const doc=view('<button>Delete</button><a href="/c/one">Sample</a><a href="/c/one">Other</a>'+
      '<form><a href="/c/two">Unknown</a></form><div hidden><a href="/c/three">Hidden</a></div>');
    const click=vi.fn();doc.addEventListener('click',click);
    const progress=vi.fn(skip);
    const result=await discoverArchived(doc,active,progress,skip);
    expect(result).toEqual({items:[{path:'/c/one',sources:['archived']}],state:'visible'});
    expect(progress).toHaveBeenCalledOnce();expect(click).not.toHaveBeenCalled();
  });
  it('never certifies an empty, filtered, stalled, or malformed page',async()=>{
    expect((await discoverArchived(view(''),active,skip,skip)).state).toBe('unavailable');
    const doc=view('<a href="/c/one">Thread</a><button>Next</button>');
    expect((await discoverArchived(doc,active,skip,skip)).state).toBe('partial');
    doc.querySelector('input')!.value='filter';
    expect((await discoverArchived(doc,active,skip,skip)).items).toHaveLength(0);
    const foreign=view('<a href="https://example.invalid/c/other">Other</a>');
    expect((await discoverArchived(foreign,active,skip,skip)).items).toHaveLength(0);
  });
  it('re-checks authorization between pages and refuses a redirected or ordinary tab',async()=>{
    const doc=view('<a href="/c/one">Thread</a>');
    await expect(discoverArchived(doc,async()=>false,skip,skip)).rejects.toThrow('cancelled');
    await expect(discoverArchived(view('','https://chatgpt.com/'),active,skip,skip)).rejects.toThrow('changed');
    history.replaceState({},'',ARCHIVED);
    const check=vi.fn(active).mockResolvedValueOnce(true).mockRejectedValueOnce(Error('account'));
    await expect(discoverArchived(doc,check,skip,skip)).rejects.toThrow('account');
  });
});
