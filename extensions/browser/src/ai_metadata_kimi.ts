import { type Target, validMs } from './ai_metadata_dom';

// Only inspect own data properties. A getter on the committed path makes
// the projection ambiguous, including on optional fields such as isStreaming.
function field(obj: unknown, key: string): unknown {
  if (!obj || typeof obj !== 'object') return;
  const d = Object.getOwnPropertyDescriptor(obj, key);
  if (d && !('value' in d)) throw Error('unexpected accessor');
  return d?.value;
}

function createdAt(segment: object): number | undefined {
  const streaming = field(segment, 'isStreaming');
  if (streaming != null && streaming !== false) return;
  const stamp = field(segment, 'createTime');
  const seconds = field(stamp, 'seconds'), nanos = field(stamp, 'nanos');
  if (typeof seconds !== 'bigint' || typeof nanos !== 'number' ||
      !Number.isInteger(nanos) || nanos < 0 || nanos >= 1_000_000_000) return;
  const ms = Number(seconds) * 1000 + Math.floor(nanos / 1_000_000);
  if (validMs(ms)) return ms;
}

/** Match the mounted Vue tree to an independently derived list of visible
 * rows. A virtual window without the session root cannot prove its branch. */
export function kimiTimes(rows: Target[], session: string): [number, number][] {
  if (!session || !rows.length || rows.length > 20_000 || rows[0].role !== 'user') return [];
  try {
    const root = rows[0].el.ownerDocument.querySelector('[data-v-app]');
    if (!root) return [];
    const slots = new Map<unknown, number>();
    const ids = new Set([session]);
    for (const [slot, {el, id, role}] of rows.entries()) {
      if (!id || ids.has(id) || slots.has(el) || !root.contains(el) ||
          el.getAttribute('data-archer-id') !== id || (role !== 'user' && role !== 'assistant')) return [];
      ids.add(id);
      slots.set(el, slot);
    }

    const result: [number, number][] = [];
    const state = new Map<object, 'visiting' | 'complete'>();
    let budget = 100_000, next = 0, previous = 0;
    function visit(node: unknown, depth: number) {
      if (--budget < 0 || depth > 384) throw Error('oversized tree');
      if (!node || typeof node !== 'object') return;
      // Vue can share the same vnode through subTree and a slot's child
      // array. Revisit neither it nor its descendants. A back edge from
      // the active path is a cycle, not a second view of a mounted node.
      const status = state.get(node);
      if (status === 'complete') return;
      if (status === 'visiting') throw Error('cyclic vnode');
      state.set(node, 'visiting');
      project(node, depth);
      state.set(node, 'complete');
    }
    function project(node: object, depth: number) {
      const component = field(node, 'component');
      // The wrapping component often points at the exact same DOM element.
      // Only the host vnode's immediate children can identify the segment.
      if (component != null) visit(field(component, 'subTree'), depth + 1);
      const slot = component == null ? slots.get(field(node, 'el')) : undefined;
      const children = field(node, 'children');
      if (!Array.isArray(children)) return;
      const size = field(children, 'length');
      if (typeof size !== 'number' || !Number.isSafeInteger(size) || size < 0 || size > budget) {
        throw Error('invalid child list');
      }
      if (slot === undefined) {
        for (let i = 0; i < size; i++) visit(field(children, String(i)), depth + 1);
        return;
      }
      if (slot !== next++) throw Error('unexpected row order');
      budget -= size;
      let segment: object | undefined;
      for (let i = 0; i < size; i++) {
        const item = field(field(field(children, String(i)), 'props'), 'segment');
        if (item === undefined) continue;
        if (segment || !item || typeof item !== 'object') throw Error('ambiguous segment');
        segment = item;
      }
      const row = rows[slot];
      if (!segment || field(segment, 'id') !== row.id ||
          field(segment, 'role') !== (row.role === 'user' ? 2 : 3) ||
          field(segment, 'parentId') !== (slot ? rows[slot - 1].id : session)) {
        throw Error('unverified branch');
      }
      const ms = createdAt(segment);
      if (ms === undefined) return;
      if (ms < previous) throw Error('reversed times');
      previous = ms;
      result.push([slot, ms]);
    }
    visit(field(root, '_vnode'), 0);
    return next === rows.length ? result : [];
  } catch {
    return [];
  }
}
