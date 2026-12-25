const WORKBENCH = 'http://127.0.0.1:8765';
const STANDALONE = 'http://127.0.0.1:8741';

export function isLocalHub(base: string): boolean {
  return /^http:\/\/(?:127\.0\.0\.1|localhost|\[::1\])(?::\d{1,5})?$/i.test(base) && URL.canParse(base);
}

// Only the built-in pair is interchangeable. A custom endpoint is an
// explicit destination, including when it is unavailable.
export function hubEndpoints(configured: string, workbenchOnly = false): string[] {
  const primary = configured.trim().replace(/\/$/, '');
  if (!isLocalHub(primary)) return [];
  if (workbenchOnly && primary.endsWith(':8741')) {
    return primary === STANDALONE ? [WORKBENCH] : [];
  }
  if (primary === WORKBENCH && !workbenchOnly) return [WORKBENCH, STANDALONE];
  return primary === STANDALONE ? [STANDALONE, WORKBENCH] : [primary];
}
