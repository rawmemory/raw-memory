import { context, META_EVENT, targets, validMs, type Kind } from './ai_metadata_dom';

export const MAX_METADATA_ROWS = 20_000;
// Hard upper bound on serialized CustomEvent.detail length from untrusted page replies.
export const MAX_METADATA_DETAIL_CHARS = 655_360;
// Maximum parsed entry count: <= MAX_METADATA_ROWS [slot,ms] pairs or [total, ...positions].
export const MAX_METADATA_ENTRIES = MAX_METADATA_ROWS + 1;

/** The page is untrusted. A response can only annotate an existing DOM marker
 * with a timestamp or position in a loaded virtual list. It cannot add a session, message, role, body or command.
 * A fresh reply name limits cross-talk, not a security boundary. */
function response(doc: Document, kind: Kind) {
  try {
    const scope = context(doc,kind);
    const win = doc.defaultView;
    if (!scope || !win) return;
    const rows = targets(doc,kind);
    if (!rows.length || rows.length > MAX_METADATA_ROWS) return;
    const maxDetailChars = Math.min(MAX_METADATA_DETAIL_CHARS, rows.length * 32 + 2);

    const key = kind + win.crypto.randomUUID();
    const reply = META_EVENT + ':' + key;
    let count = 0;
    let raw = '';
    const receive = (event: Event) => {
      count++;
      if (count > 1) {
        raw = '';
        return;
      }
      let data: unknown;
      try {
        data = (event as CustomEvent<unknown>).detail;
      } catch {
        return;
      }
      if (event.target === event.currentTarget && typeof data === 'string' &&
          data.length > 0 && data.length <= maxDetailChars) {
        raw = data;
      }
    };
    // A page event listener could recycle a row or swap two anchors during
    // the request. Reject even a well-formed reply if its slot order can drift.
    const changes = new win.MutationObserver(()=>{});
    changes.observe(doc,{childList:true,attributes:true,subtree:true});
    win.addEventListener(reply,receive,true);
    try {
      win.dispatchEvent(new win.CustomEvent(META_EVENT,{detail:key}));
      if (changes.takeRecords().length) return;
    } finally {
      changes.disconnect();
      win.removeEventListener(reply,receive,true);
    }
    if (count !== 1 || !raw || raw.length > maxDetailChars ||
        raw.charCodeAt(0) !== 91 || raw.charCodeAt(raw.length - 1) !== 93 ||
        context(doc,kind) !== scope) return;
    const payload: unknown = JSON.parse(raw);
    if (!Array.isArray(payload) || !payload.length || payload.length > MAX_METADATA_ENTRIES) return;
    const maxEntries = kind === 'o' ? rows.length + 1 : rows.length;
    if (payload.length > maxEntries) return;
    return {rows,payload};
  } catch { return; }
}

function request(doc: Document, kind: 'm' | 's'): Map<string,number> {
  const none = new Map<string,number>();
  try {
    const data = response(doc,kind);
    if (!data) return none;
    const {rows,payload} = data;
    if (payload.length > rows.length) return none;
    const result = new Map<string,number>();
    const conflicts = new Set<string>();
    let last = -1;
    for (const pair of payload) {
      if (!Array.isArray(pair) || pair.length !== 2) return none;
      const [slot,ms] = pair;
      if (!Number.isInteger(slot) || slot <= last || slot >= rows.length || !validMs(ms)) return none;
      last = slot;
      const {el,id,role} = rows[slot];
      if (!el.isConnected || el.ownerDocument !== doc) return none;
      const name = role ? role + ':' + id : id;
      if (result.has(name) && result.get(name) !== ms) conflicts.add(name);
      result.set(name,ms);
    }
    for (const k of conflicts) result.delete(k);
    return result;
  } catch { return none; }
}

export const messageTimes = (doc: Document) => request(doc,'m');
export const sidebarRevisions = (doc: Document) => request(doc,'s');

/** Only annotate already mounted IDs. A loaded list is a lower bound on
 * remote history. Its positions are valid only within that list. */
export function doubaoOrder(doc: Document) {
  const reply = response(doc,'o');
  if (!reply) return;
  const {rows,payload} = reply;
  const total: unknown = payload[0];
  if (typeof total !== 'number' || !Number.isSafeInteger(total) || total < rows.length || total > MAX_METADATA_ROWS ||
      rows.length + 1 !== payload.length) return;
  const positions = new Map<string,number>();
  const occupied = new Set<number>();
  for (const [slot,{el,id}] of rows.entries()) {
    const n: unknown = payload[slot+1];
    if (!el.isConnected || el.ownerDocument !== doc || el.getAttribute('data-message-id') !== id ||
        typeof n !== 'number' || !Number.isSafeInteger(n) || n < 0 || n >= total ||
        positions.has(id) || occupied.has(n)) return;
    positions.set(id,n);
    occupied.add(n);
  }
  return {total,positions};
}
