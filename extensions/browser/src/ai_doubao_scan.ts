import { doubaoOrder } from './ai_metadata';
import { type HistoryProgress, historyWindow, mergeTurnTime } from './ai_history_progress';
import { HISTORY_MAX_CHARS, HISTORY_MAX_TURNS, type AiPage, type AiTurn } from './ai_sites';

const ROW = '.v_list_row [data-testid="message_content"][data-message-id]';

// A background tab may throttle timers. Wake when the virtualizer mounts
// rows. The fallback also handles long messages covering multiple screens.
function seek(host: Element, offset: number) {
  return new Promise<void>(resolve => {
    const finish = () => {
      observer.disconnect();
      clearTimeout(timer);
      resolve();
    };
    const observer = new MutationObserver(records => {
      if (records.some(r => r.type === 'attributes' || [...r.addedNodes].some(n =>
        n instanceof Element && (n.matches(ROW) || n.querySelector(ROW))))) finish();
    });
    const timer = setTimeout(finish, 180);
    observer.observe(host, {childList:true, subtree:true, attributes:true, attributeFilter:['data-message-id']});
    host.scrollTop = offset;
  });
}

interface Slot {
  turn: AiTurn;
  offset: number;
}

/** The page supplies only the order of already rendered IDs. A slot can
 * never supply text, identity, time or role. Missing slots remain gaps. */
export async function scanOrdered(
  doc: Document, host: Element, read: () => AiPage | null, guard: () => Promise<void>, progress: HistoryProgress,
): Promise<AiPage | undefined> {
  const url = doc.URL;
  async function check() {
    await guard();
    if (!host.isConnected || host.ownerDocument !== doc || url !== doc.URL) throw Error('changed');
  }
  await check();
  const first = doubaoOrder(doc);
  if (!first?.positions.size || !Number.isSafeInteger(first.total) || first.total < 200 ||
      first.total > HISTORY_MAX_TURNS || !host.clientHeight) return;
  const total = first.total;
  const slots = new Map<number, Slot>();
  const indices = new Map<string, number>();
  const owners = new Map<number, string>();
  const conflicts = new Set<number>();
  const hints = new Map<number, number>();
  const refresh = new Set<number>();
  const extent = () => Math.max(0, host.scrollHeight - host.clientHeight);
  const upward = host.scrollTop > extent() / 2;
  let pageInfo: AiPage | undefined;
  let chars = 0, previews = 0, partial = false, stopped = false, samples = 0;
  let previous = '';

  // Confirm both directions, even for mounted IDs whose body was still
  // missing at the time. A reused slot or moved ID invalidates that slot.
  function consistent(order: NonNullable<ReturnType<typeof doubaoOrder>>) {
    if (order.total !== total || order.positions.size > total) return false;
    for (const [id,i] of order.positions) {
      if (!id || !Number.isInteger(i) || i < 0 || i >= total) return false;
      const prior = indices.get(id);
      if ((prior !== undefined && prior !== i) || (owners.has(i) && owners.get(i) !== id)) {
        if (prior !== undefined) conflicts.add(prior);
        conflicts.add(i);
        return false;
      }
      indices.set(id,i);
      owners.set(i,id);
    }
    return true;
  }

  if (!consistent(first)) return;

  async function sample(offset: number, initial = false, force = false) {
    await check();
    if (progress.expired() || ++samples > HISTORY_MAX_TURNS * 2) { stopped = true; return; }
    if (!initial) await seek(host, offset);
    await check();
    if (progress.expired()) { stopped = true; return; }
    let proof = doubaoOrder(doc);
    const fingerprint = () => JSON.stringify([...(proof?.positions ?? [])]);
    if (!proof?.positions.size || (!initial && previous === fingerprint())) {
      // The first mutation can be removal of the previous band.
      await new Promise<void>(resolve => setTimeout(resolve, 120));
      await check();
      if (progress.expired()) { stopped = true; return; }
      proof = doubaoOrder(doc);
    }
    if (!proof?.positions.size) { partial = true; return; }
    if (!consistent(proof)) { stopped = true; return; }
    const signature = fingerprint();
    if (!initial && !force && previous === signature) return;
    // Overscan can retain media many screens away. Record the measured
    // center of the actual message row, not where the viewport happened
    // to be when its ID was first mounted.
    const frame = host.getBoundingClientRect();
    const loading = new Set<number>();
    for (const node of host.querySelectorAll(ROW)) {
      const i = proof.positions.get(node.getAttribute('data-message-id')!);
      if (i === undefined) continue;
      const box = node.closest('.v_list_row')!.getBoundingClientRect();
      if (box.height && frame.height) {
        const center = host.scrollTop + box.top - frame.top + (box.height - frame.height) / 2;
        hints.set(i, Math.min(extent(), Math.max(0, Math.round(center))));
      }
      if (node.querySelector('[aria-busy="true"],[data-loading="true"]') ||
          [...node.querySelectorAll('img')].some(img => !img.complete)) loading.add(i);
    }
    for (const i of loading) refresh.add(i);
    const page = historyWindow(read, !!pageInfo);
    if (page === undefined) { stopped = true; return; }
    if (!page?.turns.length) { partial = true; return; }
    if (page.provider !== 'doubao' || (pageInfo && page.session !== pageInfo.session)) throw Error('changed');
    const after = doubaoOrder(doc);
    if (!after?.positions.size) { partial = true; return; }
    if (!consistent(after)) { stopped = true; return; }
    previous = signature;
    pageInfo ??= page;
    partial ||= page.incomplete;
    const y = host.scrollTop;
    for (const t of page.turns) {
      const id = t.id;
      if (!id || t.pending || !t.text) { partial = true; continue; }
      const i = proof.positions.get(id);
      if (i === undefined || after.positions.get(id) !== i) {
        partial = true;
        continue;
      }
      const old = slots.get(i)?.turn;
      if (conflicts.has(i)) continue;
      const turn = old ? mergeTurnTime(t, old) : {...t};
      if (old && (old.role !== t.role || old.text !== t.text)) {
        conflicts.add(i);
        continue;
      }
      if (old && (old.attachments ?? 0) > (t.attachments ?? 0)) {
        turn.attachments = old.attachments;
        turn.images = old.images;
      } else if (old && old.attachments === t.attachments && (old.images?.length ?? 0) > (t.images?.length ?? 0)) {
        turn.images = old.images;
      }
      if (!loading.has(i)) refresh.delete(i);
      if (!old) chars += turn.text.length;
      if (chars > HISTORY_MAX_CHARS) { stopped = true; return; }
      const bytes = (row?: AiTurn) => row?.images?.reduce((sum, p) => sum + p.png.length, 0) ?? 0;
      previews -= bytes(old);
      if (previews + bytes(turn) > 12 * 1024 * 1024) { delete turn.images; partial = true; }
      previews += bytes(turn);
      slots.set(i, {turn, offset:hints.get(i) ?? y});
    }
    progress.record(slots.size, upward ? extent() - y : y);
  }

  // When all rows remain mounted, scrolling can hydrate the nearby cards
  // and change the text of neighboring messages. Visit empty locations
  // before taking two independent snapshots at the same scroll position.
  const mounted = first.positions.size === total && indices.size === total;
  if (mounted) {
    const empty = [...host.querySelectorAll(ROW)].filter(el =>
      !el.textContent?.trim() && !el.querySelector('img,video,audio,canvas'));
    for (const el of empty) {
      if (progress.expired()) { stopped = true; break; }
      await check();
      const row = el.closest('.v_list_row');
      if (!row || !host.contains(row)) { partial = true; continue; }
      const box = row.getBoundingClientRect();
      const target = host.scrollTop + box.top - host.getBoundingClientRect().top +
        (box.height - host.clientHeight) / 2;
      await seek(host, Math.min(extent(), Math.max(0, target)));
    }
    if (empty.length) await new Promise<void>(resolve=>setTimeout(resolve, 700));
  }
  await sample(host.scrollTop, true);
  if (!pageInfo || !slots.size) { await check(); return; }
  if (mounted && !stopped) {
    await new Promise<void>(resolve=>setTimeout(resolve, 500));
    await sample(host.scrollTop, false, true);
  }
  // Keep the intended cursor separate from a transient tail restoration.
  // One unsolicited jump must not end the sweep or restart it from scratch.
  let cursor = host.scrollTop, stalled = 0;
  while (!mounted && !stopped && slots.size < total) {
    const before = host.scrollTop;
    const next = upward ? Math.max(0, cursor - host.clientHeight * 3) : Math.min(extent(), cursor + host.clientHeight * 3);
    if (Math.abs(cursor - next) < 1) break;
    await sample(next);
    if (!stopped && Math.abs(host.scrollTop - next) > host.clientHeight) {
      await sample(Math.min(next, extent()), false, true);
    }
    stalled = Math.abs(host.scrollTop - before) < 1 ? stalled + 1 : 0;
    if (stalled >= 3) break;
    cursor = Math.min(next, extent());
  }

  // Revisit mounted rows which had no body or still had loading media.
  // Force a fresh read even if the same IDs are still in the viewport.
  const revisit = new Set<number>();
  for (const [i, y] of hints) if (!mounted && (!slots.has(i) || refresh.has(i))) revisit.add(y);
  for (const i of refresh) if (!mounted && !hints.has(i) && slots.has(i)) revisit.add(slots.get(i)!.offset);
  const backward = host.scrollTop > extent() / 2;
  for (const y of [...revisit].sort((a,b) => backward ? b-a : a-b)) {
    if (stopped) break;
    await sample(y, false, true);
  }

  // Bisect only intervals around missing absolute positions. The next pass
  // splits around the new anchors, so dense regions get smaller steps.
  const fractions = [0.5, 0.5, 0.25, 0.75, 0.125, 0.875];
  const tried = new Set<number>();
  for (const fraction of fractions) {
    if (mounted || stopped || slots.size === total) break;
    const offsets = new Set<number>();
    for (let i = 0; i < total; ) {
      if (slots.has(i)) { i++; continue; }
      const start = i;
      while (i < total && !slots.has(i)) i++;
      const left = slots.get(start - 1)?.offset ?? 0;
      const right = slots.get(i)?.offset ?? extent();
      const target = Math.round(start === 0 ? 0 : i === total ? extent() : left + (right-left) * fraction);
      if (!tried.has(target)) offsets.add(target);
    }
    const direction = host.scrollTop > extent()/2 ? -1 : 1;
    for (const target of [...offsets].sort((a,b) => direction * (a-b))) {
      if (stopped || slots.size === total) break;
      tried.add(target);
      await sample(target);
    }
  }
  await check();
  const finalOrder = doubaoOrder(doc);
  if (!finalOrder?.positions.size || !consistent(finalOrder)) partial = true;
  const turns = [...slots].sort(([a],[b]) => a-b).filter(([i]) => !conflicts.has(i)).map(([i,s]) => ({...s.turn, history_index:i}));
  if (!turns.length) throw Error('unreadable');
  return {...pageInfo, turns, incomplete: partial || stopped || turns.length !== total ||
    refresh.size > 0 || turns[0].role !== 'user' || turns.at(-1)?.role !== 'assistant'};
}
