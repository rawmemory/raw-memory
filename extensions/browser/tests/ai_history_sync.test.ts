import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  historyPath, isHistoryStart, plan, statusOf, validJob,
  type HistoryAction, type HistoryJob, type Listing,
} from '../src/ai_history';
import { historyBatches, HistorySync, type HistoryIO } from '../src/ai_history_sync';
import type { AiPage } from '../src/ai_sites';

const base = 'http://127.0.0.1:8765';
const scope = 'a'.repeat(64);
const epoch = 1_770_000_000_000;
const day = 86_400_000;
const tab = 17;
const first = {path:'/c/first', revision:100};
const second = {path:'/c/second', revision:200};
const page = (session: string, n = 2): AiPage => ({
  provider:'chatgpt', session, title:'Synthetic topic', incomplete:false,
  turns: Array.from({length:n}, (_, i) => i % 2
    ? {id:'answer-' + i, role:'assistant', text:'Repeated reply'}
    : {id:'prompt-' + i, role:'user', text:'Synthetic prompt', at:epoch - day + i}),
});

beforeEach(async () => {
  if (!globalThis.crypto?.subtle) {
    const {webcrypto} = await vi.importActual<{webcrypto: Crypto}>('node:crypto');
    vi.stubGlobal('crypto', webcrypto);
  }
  vi.useFakeTimers({toFake:['Date']});
  vi.setSystemTime(epoch);
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

/** Copies at both storage boundaries simulate the MV3 worker losing all RAM. */
class MemoryIO implements HistoryIO {
  entries: Listing[] = [first,second];
  disk?: HistoryJob;
  load = vi.fn<HistoryIO['load']>(async () => structuredClone(this.disk));
  store = vi.fn<HistoryIO['store']>(async job => { this.disk = structuredClone(job); });
  scope = vi.fn<HistoryIO['scope']>(async () => scope);
  authorize = vi.fn<HistoryIO['authorize']>(async () => base);
  list = vi.fn<HistoryIO['list']>(async (_, progress) => {
    const items = structuredClone(this.entries);
    await progress(items.slice(0,1));
    if (items.length > 1) await progress(items.slice(1));
    return {items, exhausted:true, reason:''};
  });
  read = vi.fn<HistoryIO['read']>(async (_, path) => page(path.split('/').at(-1)!));
  send = vi.fn<HistoryIO['send']>(async () => 0);
  cancel = vi.fn<HistoryIO['cancel']>(async () => {});
}

async function run(sync: HistorySync, action: HistoryAction = 'start', automatic = false) {
  expect(await sync.control(action,tab,automatic)).toMatchObject({ok:true});
  await sync.idle();
  return (await sync.control('status')).status;
}

// Deterministic interruption points, independent of timers and machine speed.
function gate() {
  let arrive!: () => void, release!: () => void;
  const entered = new Promise<void>(resolve => { arrive = resolve; });
  const wait = new Promise<void>(resolve => { release = resolve; });
  return {entered,release,block:async () => { arrive(); await wait; }};
}

describe('history consent and scope', () => {
  it('allows a signed-in surface but never converts untrusted targets into new tabs', () => {
    expect(isHistoryStart('https://chatgpt.com/')).toBe(true);
    expect(historyPath('/g/g-demo/c/sample')).toBe('/g/g-demo/c/sample');
    for (const path of ['/c/temp','/share/first','//example.org/c/first','/c/../first','/c/a%2Fb',
      '/c/first?temporary-chat=true','/c/first#shared','/c/login']) {
      expect(historyPath(path)).toBeNull();
      expect(isHistoryStart('https://chatgpt.com' + path)).toBe(false);
    }
    for (const url of ['http://chatgpt.com/','https://chatgpt.com.example.org/c/first',
      'https://guest@chatgpt.com/','https://chatgpt.com:8000/','https://chatgpt.com/?private=1']) {
      expect(isHistoryStart(url)).toBe(false);
    }
  });

  it('requires explicit start and local permission, leaving disabled jobs inert', async () => {
    const io = new MemoryIO(), sync = new HistorySync(io);
    await sync.wake();
    expect(await sync.control('status')).toMatchObject({ok:true,status:{phase:'off',automatic:false}});
    expect(await sync.control('resume',tab)).toMatchObject({ok:false,error:'disabled'});
    expect(await sync.control('start')).toMatchObject({ok:false,error:'tab'});
    io.authorize.mockRejectedValueOnce(Error('approval'));
    expect(await sync.control('start',tab)).toMatchObject({ok:false,error:'approval'});
    expect(io.list).not.toHaveBeenCalled();
    expect(io.store).not.toHaveBeenCalled();
  });

  it('rejects corrupt checkpoints without resetting consent or loading pages', async () => {
    const io = new MemoryIO(), sync = new HistorySync(io);
    io.load.mockResolvedValue({version:1,phase:'reading',entries:[]});
    expect(await sync.control('status')).toMatchObject({ok:false,error:'storage'});
    expect(await sync.control('start',tab)).toMatchObject({ok:false,error:'storage'});
    expect(io.store).not.toHaveBeenCalled();
    expect(io.scope).not.toHaveBeenCalled();
    expect(await sync.control('stop')).toMatchObject({ok:true,status:{phase:'off'}});
    expect(io.store).toHaveBeenCalledTimes(1);
    expect(io.disk).toBeUndefined();
  });
});

describe('history discovery and reconciliation', () => {
  it('persists paginated progress, deduplicates IDs and keeps private text out of checkpoints and status', async () => {
    const io = new MemoryIO(), sync = new HistorySync(io);
    io.entries = [first,second,{...first,path:'/g/g-sample/c/first'}];
    const summary = await run(sync);
    expect(summary).toMatchObject({phase:'done',found:2,saved:2,failed:0,partial:0,pending:0,
      messages:4,undated:2,scanned:true,automatic:false});
    expect(io.scope).toHaveBeenCalledWith(tab);
    expect(io.read.mock.calls.map(([account,path]) => [account,path])).toEqual([[scope,first.path],[scope,second.path]]);
    expect(io.send).toHaveBeenCalledTimes(2);
    const checkpoints = io.store.mock.calls.map(([job]) => job!);
    expect(checkpoints.every(job=>validJob(job))).toBe(true);
    expect(checkpoints.map(statusOf)).toEqual(expect.arrayContaining([
      expect.objectContaining({phase:'discovering',found:1,scanned:false}),
      expect.objectContaining({phase:'reading',saved:1,pending:1}),
    ]));
    expect(JSON.stringify(checkpoints)).not.toMatch(/Synthetic|Repeated/);
    expect(JSON.stringify(summary)).not.toMatch(/Synthetic|Repeated|first|second|aaaa|127\.0/);
    expect(validJob({...io.disk,entries:[...io.disk!.entries,io.disk!.entries[0]]})).toBe(false);
    expect(validJob({...io.disk,base:'https://example.org'})).toBe(false);
    expect(validJob({...io.disk,entries:[{path:'/c/share',pending:true}]})).toBe(false);
  });

  it('skips stable revisions, rechecks versionless threads, sends changed content and discovers new sessions', async () => {
    const io = new MemoryIO(), sync = new HistorySync(io);
    io.entries = [first,{path:second.path}];
    await run(sync);
    io.read.mockClear();
    io.send.mockClear();
    await run(sync,'refresh');
    expect(io.read.mock.calls.map(([,path]) => path)).toEqual([second.path]);
    expect(io.send).not.toHaveBeenCalled();
    io.entries = [{...first,revision:101},{path:second.path},{path:'/c/newly-seen'}];
    io.read.mockImplementation(async (_,path) => page(path.split('/').at(-1)!,path === first.path ? 4 : 2));
    expect(await run(sync,'refresh')).toMatchObject({saved:3,messages:8,undated:4});
    expect(io.send.mock.calls.map(([,batch]) => batch.session)).toEqual(['first','newly-seen']);
  });

  it('retains prior work when a listing stops early, then retries discovery', async () => {
    const io = new MemoryIO(), sync = new HistorySync(io);
    await run(sync);
    io.list.mockResolvedValueOnce({items:[first],exhausted:false,reason:'limit'});
    expect(await run(sync,'refresh')).toMatchObject({found:2,saved:2,scanned:false,reason:'limit'});
    expect(await run(sync,'retry')).toMatchObject({found:2,saved:2,scanned:true,reason:''});
    expect(io.list).toHaveBeenCalledTimes(3);
    expect(io.send).toHaveBeenCalledTimes(2);
    expect(() => plan([{path:'/share/unsafe'}],[],true)).toThrow('list');
  });

  it('does not turn a missing list into a successful empty account', async () => {
    const io = new MemoryIO();
    io.entries = [];
    expect(await run(new HistorySync(io))).toMatchObject({phase:'blocked',scanned:false,reason:'empty'});
    expect(io.read).not.toHaveBeenCalled();
  });

  it('retains occurrence numbers and original times across length and turn boundaries', () => {
    const transcript = page('long',51);
    const packets = historyBatches(transcript,epoch);
    expect(packets.map(b=>b.turns.length)).toEqual([24,24,3]);
    expect(packets.every(b=>b.history && b.observed_at === epoch && b.host === 'chatgpt.com')).toBe(true);
    const turns = packets.flatMap(b=>b.turns);
    expect(turns.map(t=>t.index)).toEqual(transcript.turns.map((_,i)=>i));
    expect(turns[48]).toMatchObject({id:'prompt-48',occurrence:24,at:epoch-day+48});
    expect(turns[49]).toMatchObject({id:'answer-49',occurrence:24});
    expect(turns[49].at).toBeUndefined();
    const large = page('large',4);
    for (const turn of large.turns) turn.text = 'x'.repeat(60000);
    expect(historyBatches(large,epoch).map(b=>b.turns.length)).toEqual([3,1]);
    large.turns[3].text += 'x';
    expect(() => historyBatches(large,epoch)).toThrow('unreadable');
  });
});

describe('history interruption and recovery', () => {
  it('pauses a read in progress, ignores stale results and resumes only pending entries', async () => {
    const io = new MemoryIO(), sync = new HistorySync(io), hold = gate();
    io.read.mockResolvedValueOnce(page('first')).mockImplementationOnce(async () => {
      await hold.block();
      return page('second');
    });
    await sync.control('start',tab,true);
    await hold.entered;
    expect(await sync.control('start',tab)).toMatchObject({ok:false,error:'busy'});
    expect(await sync.control('pause')).toMatchObject({ok:true,status:{phase:'paused',saved:1,pending:1}});
    expect(io.read.mock.calls[1][2]()).toBe(false);
    hold.release();
    await sync.idle();
    vi.setSystemTime(epoch + day);
    await sync.wake();
    expect(io.send).toHaveBeenCalledTimes(1);
    io.scope.mockResolvedValueOnce('b'.repeat(64));
    expect(await sync.control('resume',tab)).toMatchObject({ok:false,error:'account'});
    expect(io.disk?.phase).toBe('paused');
    expect(await run(sync,'resume')).toMatchObject({phase:'done',saved:2,pending:0,automatic:true});
    expect(io.list).toHaveBeenCalledTimes(1);
    expect(io.send.mock.calls.map(([,b]) => b.session)).toEqual(['first','second']);
  });

  it('stops during discovery without restoring a checkpoint from a delayed callback', async () => {
    const io = new MemoryIO(), sync = new HistorySync(io), hold = gate();
    io.list.mockImplementationOnce(async (_,progress) => {
      await progress([first]);
      await hold.block();
      await progress([second]);
      return {items:io.entries,exhausted:true,reason:''};
    });
    await sync.control('start',tab,true);
    await hold.entered;
    expect(io.disk?.entries).toHaveLength(1);
    expect(await sync.control('stop')).toMatchObject({ok:true,status:{phase:'off',found:0,automatic:false}});
    hold.release();
    await sync.idle();
    vi.setSystemTime(epoch + day);
    await new HistorySync(io).wake();
    expect(io.disk).toBeUndefined();
    expect(io.read).not.toHaveBeenCalled();
  });

  it('rechecks privacy before each batch, leaving the entire session pending on withdrawal', async () => {
    const io = new MemoryIO(), sync = new HistorySync(io);
    io.read.mockResolvedValueOnce(page('first',26));
    io.send.mockImplementationOnce(async () => {
      io.authorize.mockRejectedValue(Error('privacy'));
      return 0;
    });
    expect(await run(sync)).toMatchObject({phase:'blocked',reason:'privacy',pending:2,saved:0});
    expect(io.authorize).toHaveBeenLastCalledWith(base);
    expect(io.send).toHaveBeenCalledTimes(1);
    await sync.settingsChanged();
    expect(io.disk).toMatchObject({phase:'paused',reason:'disabled'});
    expect(io.cancel).toHaveBeenCalled();
    vi.setSystemTime(epoch + day);
    await sync.wake();
    expect(io.read).toHaveBeenCalledTimes(1);
  });

  it('restarts discovery after a worker is lost between listing pages', async () => {
    const io = new MemoryIO(), sync = new HistorySync(io), hold = gate();
    io.list.mockImplementationOnce(async (_,progress) => {
      await progress([first]);
      await hold.block();
      return {items:io.entries,exhausted:true,reason:''};
    });
    await sync.control('start',tab);
    await hold.entered;
    const restart = new MemoryIO();
    restart.disk = structuredClone(io.disk);
    expect(statusOf(restart.disk)).toMatchObject({phase:'discovering',found:1,scanned:false});
    await sync.control('pause');
    hold.release();
    await sync.idle();
    const recovered = new HistorySync(restart);
    await recovered.wake();
    await recovered.idle();
    expect(restart.list).toHaveBeenCalledTimes(1);
    expect(restart.send.mock.calls.map(([,b]) => b.session)).toEqual(['first','second']);
    expect(statusOf(restart.disk)).toMatchObject({phase:'done',found:2,scanned:true,saved:2});
  });

  it('holds a daily refresh if the signed-in account changes while reading a new thread', async () => {
    const io = new MemoryIO(), sync = new HistorySync(io);
    await run(sync,'start',true);
    io.send.mockClear();
    io.read.mockRejectedValueOnce(Error('account'));
    io.entries.push({path:'/c/new-entry'});
    vi.setSystemTime(epoch + day);
    await sync.wake();
    await sync.idle();
    expect(io.read).toHaveBeenLastCalledWith(scope,'/c/new-entry',expect.any(Function));
    expect(statusOf(io.disk)).toMatchObject({phase:'blocked',reason:'account',pending:1,saved:2});
    vi.setSystemTime(epoch + 2 * day);
    await sync.wake();
    await sync.idle();
    expect(io.send).not.toHaveBeenCalled();
  });

  it('recovers after termination mid-batch by replaying only the unfinished session', async () => {
    const io = new MemoryIO(), sync = new HistorySync(io), hold = gate();
    io.read.mockResolvedValueOnce(page('first')).mockResolvedValueOnce(page('second',26));
    io.send.mockImplementation(async (_,batch) => {
      if (batch.turns[0].index === 24) await hold.block();
      return 0;
    });
    await sync.control('start',tab);
    await hold.entered;
    const restart = new MemoryIO();
    restart.disk = structuredClone(io.disk);
    expect(statusOf(restart.disk)).toMatchObject({phase:'reading',pending:1,saved:1});
    await sync.control('stop');
    hold.release();
    await sync.idle();
    restart.read.mockResolvedValue(page('second',26));
    const recovered = new HistorySync(restart);
    await recovered.wake();
    await recovered.idle();
    expect(restart.list).not.toHaveBeenCalled();
    expect(restart.read).toHaveBeenCalledTimes(1);
    expect(restart.read).toHaveBeenCalledWith(scope,second.path,expect.any(Function));
    expect(restart.send.mock.calls.map(([,b]) => b.turns.length)).toEqual([24,2]);
    expect(restart.send.mock.calls[0][1]).toEqual(io.send.mock.calls[1][1]);
    expect(statusOf(restart.disk)).toMatchObject({phase:'done',pending:0,saved:2,messages:28});
  });

  it('backs off an offline send and wakes without needing another open popup', async () => {
    const io = new MemoryIO(), sync = new HistorySync(io);
    io.send.mockRejectedValueOnce(Error('offline'));
    expect(await run(sync)).toMatchObject({phase:'blocked',pending:2,reason:'offline'});
    vi.setSystemTime(epoch + 299_999);
    await sync.wake();
    expect(io.send).toHaveBeenCalledTimes(1);
    vi.setSystemTime(epoch + 300_000);
    await sync.wake();
    await sync.idle();
    expect(statusOf(io.disk)).toMatchObject({phase:'done',saved:2,pending:0});
  });

  it.each([true,false])('checks daily only with explicit opt-in, enabled=%s', async automatic => {
    const io = new MemoryIO();
    await run(new HistorySync(io),'start',automatic);
    io.entries.push({path:'/c/mobile'});
    const reboot = new HistorySync(io);
    vi.setSystemTime(epoch + day - 1);
    await reboot.wake();
    expect(io.list).toHaveBeenCalledTimes(1);
    vi.setSystemTime(epoch + day);
    await Promise.all([reboot.wake(), reboot.wake()]);
    await reboot.idle();
    expect(io.list).toHaveBeenCalledTimes(automatic ? 2 : 1);
    expect(io.send.mock.calls.map(([,b]) => b.session)).toEqual(
      automatic ? ['first','second','mobile'] : ['first','second']);
  });
});

describe('scoped incremental plans',()=>{
  it('requires an explicit resume on rate limiting, even when daily sync is on',async()=>{
    const io=new MemoryIO(), sync=new HistorySync(io);
    io.list.mockImplementationOnce(async(_,progress)=>{ await progress([first]); throw Error('backoff'); });
    expect(await run(sync,'start',true)).toMatchObject({phase:'blocked',reason:'backoff',pending:1});
    vi.setSystemTime(epoch+day);
    await sync.wake();
    expect(io.read).not.toHaveBeenCalled();
    expect(io.list).toHaveBeenCalledOnce();
    expect(await run(sync,'resume')).toMatchObject({phase:'done',saved:2});
  });
  it('persists opt-in, skips cold checks and can force verification without duplicate writes',async()=>{
    const io=new MemoryIO();
    io.list.mockImplementation(async(_,progress,_active,extended)=>{
      expect(extended).toBe(true);
      const items:Listing[]=[{...first,sources:['sidebar','project']},{...second,sources:['archived']}];
      await progress(items);
      return {items,reason:'partial',exhausted:true,
        sources:{sidebar:'visible',normal:'unavailable',project:'visible',archived:'visible'}};
    });
    const sync=new HistorySync(io);
    expect((await sync.control('start',tab,false,true)).ok).toBe(true);
    await sync.idle();
    expect(statusOf(io.disk)).toMatchObject({extended:true,additional:1,skipped:0,saved:2});
    const restart=new HistorySync(io);
    expect(await run(restart,'refresh')).toMatchObject({skipped:2,saved:2});
    expect(io.read).toHaveBeenCalledTimes(2);
    expect(await run(restart,'rescan')).toMatchObject({skipped:0,saved:2});
    expect(io.read).toHaveBeenCalledTimes(4);
    expect(io.send).toHaveBeenCalledTimes(2);
    expect(await run(restart,'retry')).toMatchObject({reason:'partial',skipped:2});
    expect(io.list).toHaveBeenCalledTimes(4);
  });
});

describe('history quality gates', () => {
  it('isolates failed and partial entries and retries them without resending healthy sessions', async () => {
    const io = new MemoryIO(), sync = new HistorySync(io);
    io.entries.push({path:'/c/third'});
    io.read.mockRejectedValueOnce(Error('timeout')).mockResolvedValueOnce({...page('second'),incomplete:true});
    expect(await run(sync)).toMatchObject({
      phase:'done',found:3,saved:2,partial:1,failed:1,pending:0,reason:'partial',errors:{timeout:1},
    });
    io.send.mockClear();
    expect(await run(sync,'retry')).toMatchObject({saved:3,partial:0,failed:0,reason:'',errors:{}});
    expect(io.list).toHaveBeenCalledTimes(1);
    expect(io.send.mock.calls.map(([,b]) => b.session)).toEqual(['first','second']);
  });

  it('keeps a partially filtered undated session resumable, and never counts a fully filtered thread', async () => {
    const io = new MemoryIO(), sync = new HistorySync(io);
    const undated = page('first');
    delete undated.turns[0].at;
    io.read.mockResolvedValueOnce(undated);
    io.send.mockResolvedValueOnce(1).mockResolvedValueOnce(2);
    expect(await run(sync)).toMatchObject({saved:1,partial:1,failed:1,messages:1,undated:1});
    expect(validJob(io.disk)).toBe(true);
    expect(await run(new HistorySync(io),'retry')).toMatchObject({saved:2,messages:4,partial:0,failed:0});
  });

  it.each([-1,0.1,3,NaN])('rejects a malformed filtering acknowledgement %s', async n => {
    const io = new MemoryIO();
    io.send.mockResolvedValueOnce(n);
    expect(await run(new HistorySync(io))).toMatchObject({saved:1,failed:1,messages:2,errors:{invalid:1}});
    expect(validJob(io.disk)).toBe(true);
  });

  it('never posts a different thread, a wrong provider, an empty body or a streaming reply', async () => {
    const io = new MemoryIO();
    io.entries.push({path:'/c/third'},{path:'/c/fourth'});
    const streaming = page('fourth',26);
    streaming.turns[25].pending = true;
    io.read.mockResolvedValueOnce(page('wrong')).mockResolvedValueOnce({...page('second'),provider:'other'})
      .mockResolvedValueOnce({...page('third'),turns:[{role:'user',text:' '}]})
      .mockResolvedValueOnce(streaming);
    expect(await run(new HistorySync(io))).toMatchObject({saved:0,failed:4,errors:{unreadable:4}});
    expect(io.send).not.toHaveBeenCalled();
  });

  it('blocks on a checkpoint write failure without reading a conversation', async () => {
    const io = new MemoryIO(), sync = new HistorySync(io);
    io.store.mockRejectedValueOnce(Error('untrusted reason'));
    const result = await sync.control('start',tab);
    expect(result).toMatchObject({ok:false,error:'storage',status:{phase:'blocked',reason:'storage'}});
    expect(JSON.stringify(result)).not.toContain('untrusted reason');
    expect(io.read).not.toHaveBeenCalled();
  });
});

it('does not reopen tabs after the user takes over, even with scheduled checks enabled',async()=>{
  const io = new MemoryIO(),job=new HistorySync(io);
  io.read.mockRejectedValueOnce(Error('interrupted'));
  expect(await run(job,'start',true)).toMatchObject({reason:'interrupted',phase:'blocked'});
  vi.setSystemTime(epoch+2*day);
  const reboot=new HistorySync(io);
  await reboot.wake();
  await reboot.idle();
  expect(io.read).toHaveBeenCalledTimes(1);
  expect(await run(reboot,'resume')).toMatchObject({phase:'done',saved:2});
});

it('preserves native list gaps between packets and never transports internal indices', () => {
  const sample = page('fixture',30);
  sample.provider = 'doubao';
  sample.incomplete = true;
  sample.turns.forEach((t,i)=>{ t.history_index = i < 24 ? i : i+1; });
  const batches = historyBatches(sample,epoch,'doubao');
  expect(batches[1].turns[0].index).toBe(25);
  expect(batches[1].turns[0]).not.toHaveProperty('history_index');
  expect(()=>historyBatches(sample,epoch,'kimi')).toThrow('unreadable');
  sample.turns[24].history_index=23;
  expect(()=>historyBatches(sample,epoch,'doubao')).toThrow('unreadable');
  delete sample.turns[24].history_index;
  expect(()=>historyBatches(sample,epoch,'doubao')).toThrow('unreadable');
});

it('cancels active lease in settingsChanged even when stored checkpoint is corrupt', async () => {
  const io = new MemoryIO();
  io.load.mockResolvedValueOnce({ version: 1, phase: 'reading', entries: 'corrupt' });
  const sync = new HistorySync(io);
  await expect(sync.settingsChanged()).rejects.toThrow('storage');
  expect(io.cancel).toHaveBeenCalledTimes(1);
});

it.each(['http://LOCALHOST:8765', 'http://[::1]:8765'])('accepts %s as a valid loopback base in validJob', hubUrl => {
  const job: HistoryJob = {
    version: 1,
    scope,
    base: hubUrl,
    phase: 'done',
    reason: '',
    automatic: false,
    scanned: true,
    listing: false,
    updatedAt: epoch,
    entries: [],
  };
  expect(validJob(job)).toBe(true);
  expect(validJob({ ...job, base: 'http://127.0.0.1:99999' })).toBe(false);
});
