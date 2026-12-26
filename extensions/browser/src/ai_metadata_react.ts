import { kimiTimes } from './ai_metadata_kimi';
import { validMs, type Target } from './ai_metadata_dom';

// Read data properties only. Never invoke a component, a getter or hooks.
const field = (obj: unknown, key: string): unknown =>
  obj && typeof obj === 'object' ? Object.getOwnPropertyDescriptor(obj,key)?.value : undefined;
const object = (obj: unknown): obj is object => !!obj && typeof obj === 'object';

function millis(raw: unknown, round = Math.round): number | undefined {
  const value = typeof raw === 'number' ? round(raw < 1e10 ? raw * 1000 : raw)
    : typeof raw === 'string' && /^\d{4}-\d\d-\d\dT.{5,32}(Z|[+-]\d\d:\d\d)$/.test(raw) ? Date.parse(raw) : NaN;
  if (validMs(value)) return value;
}

/** The DOM's React handle can still point at the other render after a commit.
 * Rebuild the path in the committed tree, checking real parent/child links.
 * Keep every cache local to a single synchronous projection. */
function committedPath() {
  const children = new Map<object,Set<object>>();
  function under(parent: object) {
    let nodes = children.get(parent);
    if (nodes) return nodes;
    nodes = new Set<object>();
    for (let c = field(parent,'child'); object(c); c=field(c,'sibling')) {
      if (nodes.has(c) || nodes.size >= 20000) throw Error('invalid child list');
      nodes.add(c);
    }
    children.set(parent,nodes);
    return nodes;
  }
  return (el: Element) => {
    const keys = Object.keys(el).filter(k=>k.startsWith('__reactFiber$'));
    if (keys.length !== 1) return [];
    const chain: object[] = [];
    let host = field(el,keys[0]);
    while (object(host) && field(host,'tag') !== 3) {
      if (chain.length > 384) return [];
      chain.push(host);
      host = field(host,'return');
    }
    if (!object(host) || !chain.length) return [];
    const root = field(field(host,'stateNode'),'current');
    if (!object(root) || (root !== host && root !== field(host,'alternate'))) return [];
    const live: object[] = [];
    let parent = root;
    for (const node of chain.reverse()) {
      const siblings = under(parent);
      const alternate = field(node,'alternate');
      const current = siblings.has(node);
      const other = object(alternate) && siblings.has(alternate);
      if (current === other) return [];
      parent = other ? alternate : node;
      live.push(parent);
    }
    return field(parent,'stateNode') === el ? live.reverse() : [];
  };
}

function sidebarStamp(fibers: object[], id: string) {
  let stamp: number | undefined;
  for (const owner of fibers.slice(0,36)) {
    const props = field(owner,'memoizedProps');
    for (const row of [props, field(props,'conversation'), field(props,'item'), field(props,'data'),
        field(props,'archivedTask'), field(props,'thread'), field(props,'conversationItem'), field(props,'chat'), field(field(props,'item'),'conversation')]) {
      const raw = field(row,'update_time');
      if (raw == null) continue;
      const key = field(row,'conversation_id') ?? field(row,'conversationId') ?? field(row,'threadId') ?? field(row,'id');
      if (key !== id) continue;
      // Match the millisecond precision used by the discovery API.
      const ms = millis(raw, Math.floor);
      if (!ms || (stamp && stamp !== ms)) return;
      stamp = ms;
    }
  }
  return stamp;
}

function snapshots(owner: object) {
  const result = new Set<object>();
  function inspect(value: unknown) {
    if (object(value) && field(value,'renderedConversation') && Array.isArray(field(value,'renderedTurns'))) {
      result.add(value);
    }
  }
  // One observed conversation owner has 254 cache rows. Bound total
  // inspection per owner; sibling turns share the cached result.
  let remaining = 5000;
  for (let h=field(owner,'memoizedState'); object(h); h=field(h,'next')) {
    if (--remaining < 0) throw Error('excessive state');
    const value = field(h,'memoizedState');
    inspect(value);
    if (Array.isArray(value)) inspect(field(value,'0'));
  }
  const cache = field(field(field(owner,'updateQueue'),'memoCache'),'data');
  if (Array.isArray(cache)) {
    if (cache.length > 512) throw Error('excessive cache');
    for (let i=0; i<cache.length && remaining>0; i++) {
      const block = field(cache,String(i));
      if (!Array.isArray(block)) continue;
      for (let j=0; j<block.length && remaining>0; j++, remaining--) inspect(field(block,String(j)));
    }
  }
  return result;
}

function currentBranch(conversation: object) {
  const mapping = field(conversation,'mapping');
  const path = new Set<string>();
  let id = field(conversation,'current_node');
  while (typeof id === 'string' && id.length > 0) {
    if (path.has(id) || path.size >= 32000) throw Error('invalid branch');
    const node = field(mapping,id);
    // A virtualized conversation may end at an unloaded parent.
    if (!node || field(node,'id') !== id) break;
    path.add(id);
    id = field(node,'parent');
  }
  return {mapping,path};
}

function renderTimes(session: string) {
  const ownerViews = new Map<object,Set<object>>();
  const branches = new Map<object,ReturnType<typeof currentBranch>>();

  // Many DOM turns refer to the same committed view. Index it exactly once.
  const viewIndex = new Map<object,Map<string,unknown>>();
  function turnsOf(view: object) {
    const known = viewIndex.get(view);
    if (known) return known;
    const rows = field(view,'renderedTurns');
    if (!Array.isArray(rows) || rows.length > 16000) throw Error('invalid turns');
    const index = new Map<string,unknown>();
    for (let i=0; i<rows.length; i++) {
      const row = field(rows,String(i));
      const id = field(row,'id');
      if (typeof id === 'string' && id) index.set(id,index.has(id) ? null : field(row,'turn'));
    }
    viewIndex.set(view,index);
    return index;
  }

  function resolve(fibers: object[]) {
    let selected: object | undefined;
    let turn: object | undefined;
    for (const owner of fibers) {
      const props = field(owner,'memoizedProps');
      const row = field(props,'entry');
      if (field(row,'conversationId') === session && object(row) && Array.isArray(field(field(row,'turn'),'items'))) {
        if (turn && turn !== row) return;
        turn = row;
      }
      const id = field(turn,'id');
      if (field(props,'conversationId') !== session || !turn || typeof id !== 'string' || !id) continue;
      const views = ownerViews.get(owner) ?? snapshots(owner);
      ownerViews.set(owner,views);
      for (const view of views) {
        if (turnsOf(view).get(id) !== field(turn,'turn')) continue;
        const conversation = field(view,'renderedConversation');
        if (!object(conversation) || (selected && selected !== conversation)) return;
        selected = conversation;
      }
    }
    if (!selected || !turn) return;
    const branch = branches.get(selected) ?? currentBranch(selected);
    branches.set(selected,branch);
    return {branch,items:field(field(turn,'turn'),'items')};
  }

  const rendered = new Map<Element,ReturnType<typeof resolve>>();
  return (fibers: object[], {el,id,role}: Target) => {
    if (!rendered.has(el)) rendered.set(el,resolve(fibers));
    const info = rendered.get(el);
    if (!info || !info.branch.path.has(id) || !Array.isArray(info.items) || info.items.length > 2048) return;
    let count = 0;
    for (let i=0; i<info.items.length; i++) {
      const item = field(info.items,String(i));
      if (field(item,'type') !== role+'-message' || (role === 'assistant' && field(item,'phase') !== 'final_answer')) continue;
      const alias = field(item,role === 'user' ? 'serverMessageId' : 'latestMessageId');
      if (field(item,'messageId') === id || alias === id) count++;
    }
    if (count !== 1) return;
    const message = field(field(info.branch.mapping,id),'message');
    if (field(message,'id') === id && field(field(message,'author'),'role') === role) {
      return millis(field(message,'create_time'));
    }
  };
}

function selected(list: unknown, index: unknown) {
  if (Array.isArray(list) && list.length <= 256 && typeof index === 'number' &&
      Number.isSafeInteger(index) && index >= 0 && index < list.length) return field(list,String(index));
}

/** Only consider the owner of this mounted message. No update times,
 * account data, cached branches or conversation-wide timestamps. */
function threadStamp(path: object[], row: Target, session: string, doubao: boolean) {
  let stamp: number | undefined;
  for (const owner of path.slice(0,24)) {
    const props = field(owner,'memoizedProps');
    const record = field(props, doubao ? 'message' : 'chat');
    if (!object(record)) continue;
    let at: number | undefined;
    if (doubao) {
      // A grouped answer has its own clock and an outer container message.
      if (stamp && field(record,'message_id') !== row.id) return stamp;
      if (field(record,'message_id') !== row.id || field(record,'conversation_id') !== session ||
          field(record,'user_type') !== (row.role === 'user' ? 1 : 2)) return;
      const value = field(record,'create_time');
      if (typeof value === 'string' && /^\d{10}$/.test(value)) at = millis(Number(value));
    } else {
      const sid = field(record,'sessionId');
      if (row.role !== 'assistant' || field(record,'id') !== row.id || (sid != null && sid !== session)) return;
      const q = selected(field(record,'questions'),field(record,'currentQuestionIndex'));
      if (field(q,'id') !== row.id || field(q,'temporary') === true) return;
      const answer = selected(field(q,'answers'),field(q,'currentAnswerIndex'));
      if (field(answer,'reqId') !== row.id.slice(0,32)) return;
      const value = field(answer,'createTime');
      const route = row.el.closest('[data-session-id]')?.getAttribute('data-session-id');
      const position = row.el.closest('.chat-round')?.getAttribute('data-chat-pos');
      if (route !== session || (position != null && position !== String(value))) return;
      if (validMs(value)) at = value;
    }
    if (!at || (stamp && stamp !== at)) return;
    stamp = at;
  }
  return stamp;
}

export function projectTimes(rows: Target[], session: string) {
  const host = rows[0]?.el.ownerDocument.location.hostname;
  if (host === 'www.kimi.com' || host === 'kimi.com' || host === 'kimi.moonshot.cn') return kimiTimes(rows, session);
  const doubao = host === 'www.doubao.com' || host === 'doubao.com';
  const qwen = host === 'www.qianwen.com' || host === 'qianwen.com' || host === 'tongyi.aliyun.com' || host === 'chat.qwen.ai';
  const locate = committedPath();
  const read = renderTimes(session);
  const projection: [number,number][] = [];
  for (const [slot,row] of rows.entries()) {
    const path = locate(row.el);
    const ms = doubao || qwen ? threadStamp(path,row,session,doubao)
      : row.role ? read(path,row) : sidebarStamp(path,row.id);
    if (ms) projection.push([slot,ms]);
  }
  return projection;
}

/** The list owner holds references to unloaded rows. Read only the ordered
 * identifiers, never the contents of an unmounted message. The wire result
 * is [loaded count, position of mounted slot 0, position of slot 1, ...]. */
export function projectOrder(rows: Target[], session: string): number[] | undefined {
  const locate = committedPath();
  const positions = new Map<string,number>();
  let owner: unknown;
  const wrappers = new Map<string,string>();
  for (const row of rows) {
    const path = locate(row.el);
    const props = path.slice(0,80).map(node=>field(node,'memoizedProps'));
    const message = props.map(p=>field(p,'message')).find(object);
    if (!message || field(message,'message_id') !== row.id || field(message,'conversation_id') !== session ||
        field(message,'user_type') !== (row.role === 'user' ? 1 : 2)) return;
    // Some assistant blocks group distinct mounted child messages. Keep
    // their native IDs. An outer ID alone cannot prove a child's position.
    for (const p of props.slice(0,24)) {
      const group = field(p,'message');
      if (field(group,'content_type') !== 67 || field(group,'conversation_id') !== session ||
          field(group,'user_type') !== 2 || row.role !== 'assistant') continue;
      const key = field(group,'message_id');
      if (typeof key !== 'string' || (wrappers.has(row.id) && wrappers.get(row.id) !== key)) return;
      if (key !== row.id) wrappers.set(row.id,key);
    }
    const parent = props.find(p=>typeof field(p,'enableLoadMore') === 'boolean' && Array.isArray(field(p,'dataList')));
    if (!parent || (owner && owner !== parent)) return;
    owner = parent;
  }
  const list = field(owner,'dataList');
  if (!Array.isArray(list) || !list.length || list.length > 32000) return;
  for (let i=0; i<list.length; i++) {
    const block = field(list,String(i));
    if (field(block,'type') !== 'block') continue;
    if (field(block,'conversationId') !== session) return;
    const data = field(block,'data');
    if (!Array.isArray(data) || data.length !== 1) return;
    const item = field(data,'0');
    const id = field(item,'messageId');
    if (field(item,'isLocalMessage') !== false || typeof id !== 'string' ||
        !/^\d{1,32}$/.test(id) || positions.has(id) || positions.size >= 20000) return;
    positions.set(id,positions.size);
  }
  if (wrappers.size) {
    // Expand groups only when the entire ordered list is mounted, every
    // block matches one DOM row and all children agree on their owner.
    // A partial list could shift the positions of all subsequent messages.
    let previous: Element | null = null;
    let group = -1;
    const seen = new Set<Element>();
    for (const row of rows) {
      const container = row.el.closest('.v_list_row');
      if (!container) return;
      if (container !== previous) {
        if (seen.has(container)) return;
        previous = container;
        seen.add(container);
        group++;
      } else if (!wrappers.has(row.id)) return;
      if (positions.get(wrappers.get(row.id) ?? row.id) !== group) return;
    }
    if (group+1 !== positions.size) return;
    return [rows.length,...rows.map((_,i)=>i)];
  }
  const result = [positions.size];
  for (const row of rows) {
    const index = positions.get(row.id);
    if (index === undefined) return;
    result.push(index);
  }
  return result;
}
