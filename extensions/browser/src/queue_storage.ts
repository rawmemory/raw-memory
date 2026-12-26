/** Both queues use the same extension quota. Check aggregate usage only when a
 * queue grows large. Serialize the large writes in this worker, without holding
 * the lock during delivery. Shrinking/clearing data must always remain possible. */
const LARGE_QUEUE = 3 * 1024 * 1024;
const RESERVED = 256 * 1024; // room for consent changes, checkpoints and failure receipts
let writing = Promise.resolve();

export function storeQueue(key: string, rows: unknown, bytes: number): Promise<void> {
  const local = chrome.storage.local;
  const save = () => local.set({ [key]: rows });
  if (bytes < LARGE_QUEUE || !local.QUOTA_BYTES || !local.getBytesInUse) return save();

  const step = writing.then(async () => {
    const [total, previous] = await Promise.all([local.getBytesInUse(null), local.getBytesInUse(key)]);
    const growth = key.length + bytes - previous;
    if (growth > 0 && total + growth > local.QUOTA_BYTES - RESERVED) {
      throw new Error('Shared offline storage is full');
    }
    await save();
  });
  writing = step.catch(() => {});
  return step;
}
